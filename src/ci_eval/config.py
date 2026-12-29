"""统一配置加载与校验模块。

设计原则：
1. 路径一律基于 project_root 解析，不依赖进程当前工作目录 (cwd)。
2. 真实配置从 config/service.yaml 加载，缺失时回退默认值，环境变量可按需覆盖。
3. 密码等敏感字段在拼装连接串时进行 RFC 3986 URL 编码，且绝不输出到日志。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import yaml

# 默认将 src/ci_eval/config.py 向上三级定位为工程根目录
DEFAULT_PROJECT_ROOT = Path(__file__).resolve().parents[2]


@dataclass
class DatabaseConfig:
    backend: str = "sqlite"  # "sqlite" | "postgres"
    host: str = "localhost"
    port: int = 5432
    name: str = "ci_eval"
    user: str = "ci_eval_user"
    password: str = ""
    sqlite_path: str = "data/ci_eval.sqlite3"

    @property
    def postgres_dsn(self) -> str:
        """构造安全的 PostgreSQL DSN（正确转义特殊字符密码）。"""
        encoded_user = quote_plus(self.user)
        encoded_pwd = quote_plus(self.password)
        auth = f"{encoded_user}:{encoded_pwd}@" if self.password else f"{encoded_user}@"
        return f"postgresql://{auth}{self.host}:{self.port}/{self.name}"


@dataclass
class RedisConfig:
    host: str = "localhost"
    port: int = 6379
    db: int = 0
    password: str = ""

    @property
    def url(self) -> str:
        """构造安全的 Redis URL（正确转义特殊字符密码）。"""
        auth = f":{quote_plus(self.password)}@" if self.password else ""
        return f"redis://{auth}{self.host}:{self.port}/{self.db}"


@dataclass
class S3Config:
    enabled: bool = False
    endpoint_url: str = ""
    # 可选：面向宿主/浏览器签发预签名 URL 时使用的外部地址（如容器内传 http://minio:9000，对外签 http://localhost:9000）
    public_endpoint_url: str = ""
    bucket: str = ""
    access_key: str = ""
    secret_key: str = ""
    region: str = "us-east-1"
    presign_expires_seconds: int = 3600
    ensure_bucket: bool = True

    @property
    def effective_public_endpoint_url(self) -> str:
        return self.public_endpoint_url or self.endpoint_url

    @property
    def is_configured(self) -> bool:
        return bool(
            self.enabled
            and self.endpoint_url
            and self.bucket
            and self.access_key
            and self.secret_key
        )


@dataclass
class QueueConfig:
    backend: str = "local"  # "local" | "celery"
    concurrency: int = 2
    eval_queue: str = "celery"
    cleanup_queue: str = "cleanup"
    visibility_timeout_seconds: int = 7200


@dataclass
class RuntimeConfig:
    mode: str = "docker"  # "docker" | "mock"
    image_dir: str = "environment/image"
    skills_dir: str = "environment/skills"
    settings_file: str = "environment/settings.json"
    container_cpus: str = "4.0"
    container_memory: str = "8g"
    container_pids_limit: int = 512
    clean_eval_container: bool = True
    allow_placeholder_skills: bool = False


@dataclass
class TimeoutConfig:
    step2_reproduce_heal_seconds: int = 2700
    step3_patch_eval_seconds: int = 2400
    task_soft_time_limit_seconds: int = 6300
    task_hard_time_limit_seconds: int = 6600
    heartbeat_interval_seconds: int = 30
    heartbeat_stale_seconds: int = 300
    queued_stale_seconds: int = 86400


@dataclass
class PathsConfig:
    tasks_jsonl: str = "tasks.jsonl"
    evaluations_dir: str = "data/evaluations"
    snapshot_cache_dir: str = "data/snapshots"


@dataclass
class AppConfig:
    project_root: Path = field(default_factory=lambda: DEFAULT_PROJECT_ROOT)
    database: DatabaseConfig = field(default_factory=DatabaseConfig)
    redis: RedisConfig = field(default_factory=RedisConfig)
    s3: S3Config = field(default_factory=S3Config)
    queue: QueueConfig = field(default_factory=QueueConfig)
    runtime: RuntimeConfig = field(default_factory=RuntimeConfig)
    timeouts: TimeoutConfig = field(default_factory=TimeoutConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)

    def resolve_path(self, raw: str | Path) -> Path:
        p = Path(raw)
        return p if p.is_absolute() else (self.project_root / p).resolve()

    @property
    def tasks_jsonl_path(self) -> Path:
        return self.resolve_path(self.paths.tasks_jsonl)

    @property
    def evaluations_dir_path(self) -> Path:
        return self.resolve_path(self.paths.evaluations_dir)

    @property
    def snapshot_cache_dir_path(self) -> Path:
        return self.resolve_path(self.paths.snapshot_cache_dir)

    @property
    def image_dir_path(self) -> Path:
        return self.resolve_path(self.runtime.image_dir)

    @property
    def skills_dir_path(self) -> Path:
        return self.resolve_path(self.runtime.skills_dir)

    @property
    def settings_file_path(self) -> Path:
        return self.resolve_path(self.runtime.settings_file)

    @property
    def sqlite_db_path(self) -> Path:
        return self.resolve_path(self.database.sqlite_path)

    def validate(self) -> None:
        """校验关键架构不变量（超时预算关系等），启动时即暴露配置错误。"""
        t = self.timeouts
        if not (t.task_soft_time_limit_seconds < t.task_hard_time_limit_seconds):
            raise ValueError("task_soft_time_limit_seconds must be < task_hard_time_limit_seconds")
        if not (t.task_hard_time_limit_seconds < self.queue.visibility_timeout_seconds):
            raise ValueError(
                "task_hard_time_limit_seconds must be < queue.visibility_timeout_seconds"
            )
        stage_budget = t.step2_reproduce_heal_seconds + t.step3_patch_eval_seconds
        if t.task_soft_time_limit_seconds <= stage_budget:
            raise ValueError(
                f"task_soft_time_limit_seconds ({t.task_soft_time_limit_seconds}) "
                f"must exceed step2 + step3 budget ({stage_budget})"
            )
        if t.heartbeat_interval_seconds >= t.heartbeat_stale_seconds:
            raise ValueError("heartbeat_interval_seconds must be < heartbeat_stale_seconds")

    def redacted_summary(self) -> dict[str, Any]:
        """脱敏后的配置摘要，可安全写入日志。"""
        return {
            "project_root": str(self.project_root),
            "database_backend": self.database.backend,
            "queue_backend": self.queue.backend,
            "runtime_mode": self.runtime.mode,
            "s3_enabled": self.s3.is_configured,
            "concurrency": self.queue.concurrency,
            "clean_eval_container": self.runtime.clean_eval_container,
        }


def _merge_dataclass(instance: Any, data: dict[str, Any] | None) -> None:
    if not data:
        return
    for key, value in data.items():
        if hasattr(instance, key) and value is not None:
            setattr(instance, key, value)


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    return int(raw) if raw is not None and raw.strip() != "" else default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def load_config(
    config_path: str | Path | None = None,
    project_root: str | Path | None = None,
) -> AppConfig:
    """加载服务配置：默认值 -> YAML 文件 -> 环境变量覆盖 -> 校验。"""
    root = Path(project_root or os.getenv("CI_EVAL_PROJECT_ROOT") or DEFAULT_PROJECT_ROOT).resolve()
    cfg = AppConfig(project_root=root)

    yaml_path_raw = config_path or os.getenv("CI_EVAL_CONFIG_PATH")
    yaml_path = Path(yaml_path_raw) if yaml_path_raw else (root / "config" / "service.yaml")
    if yaml_path.exists():
        raw_data = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
        if isinstance(raw_data, dict):
            _merge_dataclass(cfg.database, raw_data.get("database"))
            _merge_dataclass(cfg.redis, raw_data.get("redis"))
            _merge_dataclass(cfg.s3, raw_data.get("s3"))
            _merge_dataclass(cfg.queue, raw_data.get("queue"))
            _merge_dataclass(cfg.runtime, raw_data.get("runtime"))
            _merge_dataclass(cfg.timeouts, raw_data.get("timeouts"))
            _merge_dataclass(cfg.paths, raw_data.get("paths"))

    # 环境变量覆盖（最高优先级）
    if v := os.getenv("CI_EVAL_DB_BACKEND"):
        cfg.database.backend = v
    if v := os.getenv("CI_EVAL_DB_HOST"):
        cfg.database.host = v
    cfg.database.port = _env_int("CI_EVAL_DB_PORT", cfg.database.port)
    if v := os.getenv("CI_EVAL_DB_NAME"):
        cfg.database.name = v
    if v := os.getenv("CI_EVAL_DB_USER"):
        cfg.database.user = v
    if v := os.getenv("CI_EVAL_DB_PASSWORD"):
        cfg.database.password = v
    if v := os.getenv("CI_EVAL_SQLITE_PATH"):
        cfg.database.sqlite_path = v

    if v := os.getenv("CI_EVAL_REDIS_HOST"):
        cfg.redis.host = v
    cfg.redis.port = _env_int("CI_EVAL_REDIS_PORT", cfg.redis.port)
    cfg.redis.db = _env_int("CI_EVAL_REDIS_DB", cfg.redis.db)
    if v := os.getenv("CI_EVAL_REDIS_PASSWORD"):
        cfg.redis.password = v

    cfg.s3.enabled = _env_bool("CI_EVAL_S3_ENABLED", cfg.s3.enabled)
    if v := os.getenv("CI_EVAL_S3_ENDPOINT_URL"):
        cfg.s3.endpoint_url = v
    if v := os.getenv("CI_EVAL_S3_PUBLIC_ENDPOINT_URL"):
        cfg.s3.public_endpoint_url = v
    if v := os.getenv("CI_EVAL_S3_BUCKET"):
        cfg.s3.bucket = v
    if v := os.getenv("CI_EVAL_S3_ACCESS_KEY"):
        cfg.s3.access_key = v
    if v := os.getenv("CI_EVAL_S3_SECRET_KEY"):
        cfg.s3.secret_key = v
    if v := os.getenv("CI_EVAL_S3_REGION"):
        cfg.s3.region = v
    cfg.s3.presign_expires_seconds = _env_int(
        "CI_EVAL_S3_PRESIGN_EXPIRES", cfg.s3.presign_expires_seconds
    )
    cfg.s3.ensure_bucket = _env_bool("CI_EVAL_S3_ENSURE_BUCKET", cfg.s3.ensure_bucket)

    if v := os.getenv("CI_EVAL_QUEUE_BACKEND"):
        cfg.queue.backend = v
    cfg.queue.concurrency = _env_int("WORKER_CONCURRENCY", cfg.queue.concurrency)

    if v := os.getenv("CI_EVAL_RUNTIME_MODE"):
        cfg.runtime.mode = v
    cfg.runtime.clean_eval_container = _env_bool(
        "CI_EVAL_CLEAN_EVAL_CONTAINER", cfg.runtime.clean_eval_container
    )
    cfg.runtime.allow_placeholder_skills = _env_bool(
        "CI_EVAL_ALLOW_PLACEHOLDER_SKILLS", cfg.runtime.allow_placeholder_skills
    )

    cfg.timeouts.step2_reproduce_heal_seconds = _env_int(
        "REPRODUCE_HEAL_TIMEOUT", cfg.timeouts.step2_reproduce_heal_seconds
    )
    cfg.timeouts.step3_patch_eval_seconds = _env_int(
        "PATCH_EVAL_TIMEOUT", cfg.timeouts.step3_patch_eval_seconds
    )
    cfg.timeouts.task_soft_time_limit_seconds = _env_int(
        "TASK_SOFT_TIME_LIMIT", cfg.timeouts.task_soft_time_limit_seconds
    )
    cfg.timeouts.task_hard_time_limit_seconds = _env_int(
        "TASK_TIME_LIMIT", cfg.timeouts.task_hard_time_limit_seconds
    )

    if v := os.getenv("CI_EVAL_TASKS_JSONL"):
        cfg.paths.tasks_jsonl = v
    if v := os.getenv("CI_EVAL_EVALUATIONS_DIR"):
        cfg.paths.evaluations_dir = v

    cfg.validate()
    return cfg
