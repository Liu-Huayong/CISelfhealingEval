"""配置加载、特殊字符密码编码、超时不变量与 cwd 无关性测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from ci_eval.config import AppConfig, load_config


def test_special_char_passwords_are_url_encoded() -> None:
    cfg = AppConfig()
    cfg.database.user = "eval@user"
    cfg.database.password = "p@ss:w/rd#?%&+"
    cfg.redis.password = "r@d:s/pwd#1"

    dsn = cfg.database.postgres_dsn
    assert "p%40ss%3Aw%2Frd%23%3F%25%26%2B" in dsn
    assert "eval%40user" in dsn
    assert "r%40d%3As%2Fpwd%231" in cfg.redis.url


def test_timeout_invariants_rejected_when_invalid() -> None:
    cfg = AppConfig()
    cfg.timeouts.task_soft_time_limit_seconds = 6600
    cfg.timeouts.task_hard_time_limit_seconds = 6600
    with pytest.raises(ValueError, match="task_soft_time_limit_seconds"):
        cfg.validate()

    cfg2 = AppConfig()
    cfg2.timeouts.task_hard_time_limit_seconds = 7500
    cfg2.queue.visibility_timeout_seconds = 7200
    with pytest.raises(ValueError, match="visibility_timeout_seconds"):
        cfg2.validate()

    cfg3 = AppConfig()
    cfg3.timeouts.step2_reproduce_heal_seconds = 4000
    cfg3.timeouts.step3_patch_eval_seconds = 3000
    cfg3.timeouts.task_soft_time_limit_seconds = 6300
    with pytest.raises(ValueError, match="must exceed step2 \\+ step3 budget"):
        cfg3.validate()


def test_load_config_independent_of_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    yaml_file = tmp_path / "config" / "service.yaml"
    yaml_file.parent.mkdir(parents=True)
    yaml_file.write_text(
        "database:\n  backend: sqlite\nqueue:\n  concurrency: 4\nruntime:\n  mode: mock\n",
        encoding="utf-8",
    )
    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)
    monkeypatch.setenv("REPRODUCE_HEAL_TIMEOUT", "2500")

    cfg = load_config(project_root=tmp_path)
    assert cfg.project_root == tmp_path.resolve()
    assert cfg.queue.concurrency == 4
    assert cfg.timeouts.step2_reproduce_heal_seconds == 2500
    assert cfg.tasks_jsonl_path == (tmp_path / "tasks.jsonl").resolve()


def test_minio_s3_env_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI_EVAL_DB_BACKEND", "postgres")
    monkeypatch.setenv("CI_EVAL_S3_ENABLED", "true")
    monkeypatch.setenv("CI_EVAL_S3_ENDPOINT_URL", "http://minio:9000")
    monkeypatch.setenv("CI_EVAL_S3_PUBLIC_ENDPOINT_URL", "http://localhost:9000")
    monkeypatch.setenv("CI_EVAL_S3_BUCKET", "ci-eval-artifacts")
    monkeypatch.setenv("CI_EVAL_S3_ACCESS_KEY", "minioadmin")
    monkeypatch.setenv("CI_EVAL_S3_SECRET_KEY", "minioadmin123")

    cfg = load_config(project_root=tmp_path)
    assert cfg.database.backend == "postgres"
    assert cfg.s3.is_configured is True
    assert cfg.s3.endpoint_url == "http://minio:9000"
    assert cfg.s3.effective_public_endpoint_url == "http://localhost:9000"
    assert cfg.s3.bucket == "ci-eval-artifacts"
