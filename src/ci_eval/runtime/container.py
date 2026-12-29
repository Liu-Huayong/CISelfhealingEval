"""评测容器运行时抽象与实现。

核心特性：
1. 资产完备性预检（check_assets_readiness）：在镜像与 Skill 尚未补齐时，
   明确指出缺失项（ImageNotReadyError / SkillNotReadyError），绝不抛出隐晦报错。
2. DockerCLIRuntime：为每个任务创建带 CPU / 内存 / PIDs 限额的隔离容器。
3. MockContainerRuntime：当 runtime.mode=mock 时，无需 Docker 镜像与真实 Skill，
   即可在本地临时目录完整演练并验证 5 阶段流水线全链路。
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import tarfile
import tempfile
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from ci_eval.config import AppConfig

logger = logging.getLogger(__name__)

REPAIR_SKILL_NAME = "ci-self-healing"
EVAL_SKILL_NAME = "patch-consistency-eval"


class ImageNotReadyError(RuntimeError):
    """评测容器镜像尚未就绪（environment/image/*.tar 缺失）。"""


class SkillNotReadyError(RuntimeError):
    """指定评测技能尚未就绪（缺失或仍为 placeholder 占位文件）。"""


class ContainerCommandError(RuntimeError):
    """容器命令执行失败。"""


@dataclass
class ExecResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False


@dataclass
class AssetReadiness:
    runtime_mode: str
    image_ready: bool
    skills_ready: dict[str, bool]
    missing_assets: list[str]

    @property
    def all_ready(self) -> bool:
        return self.image_ready and all(self.skills_ready.values())


def _is_skill_ready(skill_dir: Path, allow_placeholder: bool = False) -> bool:
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.exists():
        return False
    content = skill_md.read_text(encoding="utf-8", errors="ignore")
    if not allow_placeholder and "status: placeholder" in content:
        return False
    return True


def check_assets_readiness(config: AppConfig) -> AssetReadiness:
    """检查离线镜像与两个 Skill 的就绪状态。"""
    image_tars = (
        sorted(config.image_dir_path.glob("*.tar")) if config.image_dir_path.exists() else []
    )
    image_ready = len(image_tars) > 0

    allow_placeholder = config.runtime.allow_placeholder_skills
    skills_ready: dict[str, bool] = {}
    missing: list[str] = []

    if not image_ready:
        missing.append(f"image ({config.runtime.image_dir}/*.tar)")

    for skill_name in (REPAIR_SKILL_NAME, EVAL_SKILL_NAME):
        ready = _is_skill_ready(config.skills_dir_path / skill_name, allow_placeholder)
        skills_ready[skill_name] = ready
        if not ready:
            missing.append(
                f"skill:{skill_name} ({config.runtime.skills_dir}/{skill_name}/SKILL.md)"
            )

    return AssetReadiness(
        runtime_mode=config.runtime.mode,
        image_ready=image_ready,
        skills_ready=skills_ready,
        missing_assets=missing,
    )


class ContainerRuntime(ABC):
    """评测容器抽象接口（屏蔽 Docker 与 Mock 差异）。"""

    @abstractmethod
    def is_available(self) -> bool: ...

    @abstractmethod
    def ensure_image_loaded(self) -> str: ...

    @abstractmethod
    def assert_skill_ready(self, skill_name: str) -> Path: ...

    @abstractmethod
    def start_container(self, container_name: str, image_ref: str) -> None: ...

    @abstractmethod
    def exec(
        self,
        container_name: str,
        command: list[str] | str,
        *,
        user: str | None = None,
        workdir: str = "/workspace",
        timeout_seconds: int | None = None,
    ) -> ExecResult: ...

    @abstractmethod
    def copy_to(self, container_name: str, host_src: Path, container_dst: str) -> None: ...

    @abstractmethod
    def copy_from(self, container_name: str, container_src: str, host_dst: Path) -> bool: ...

    @abstractmethod
    def remove_container(self, container_name: str) -> None: ...

    @abstractmethod
    def list_eval_containers(self, prefix: str = "ci-eval-") -> list[str]: ...


class DockerCLIRuntime(ContainerRuntime):
    """基于 Docker CLI 的生产容器运行时（带 CPU/内存/PID 限额与镜像加载缓存）。"""

    _image_load_lock = threading.Lock()

    def __init__(self, config: AppConfig) -> None:
        self._config = config
        self._cached_image_ref: str | None = None

    def _run(
        self,
        args: list[str],
        timeout_seconds: int | None = None,
        check: bool = False,
    ) -> ExecResult:
        try:
            proc = subprocess.run(
                args,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
            res = ExecResult(
                returncode=proc.returncode,
                stdout=proc.stdout,
                stderr=proc.stderr,
                timed_out=False,
            )
        except subprocess.TimeoutExpired as exc:
            res = ExecResult(
                returncode=124,
                stdout=exc.stdout.decode("utf-8", errors="ignore")
                if isinstance(exc.stdout, bytes)
                else (exc.stdout or ""),
                stderr=exc.stderr.decode("utf-8", errors="ignore")
                if isinstance(exc.stderr, bytes)
                else (exc.stderr or ""),
                timed_out=True,
            )
        if check and res.returncode != 0:
            raise ContainerCommandError(
                f"Command failed ({res.returncode}): {' '.join(args[:4])} | {res.stderr.strip()}"
            )
        return res

    def is_available(self) -> bool:
        try:
            res = self._run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout_seconds=5)
            return res.returncode == 0
        except Exception:
            return False

    @staticmethod
    def _peek_tar_repo_tag(tar_path: Path) -> str | None:
        """从离线镜像 tar 的 manifest.json 预读 RepoTags，避免重复 docker load。"""
        try:
            with tarfile.open(tar_path, "r") as tf:
                member = tf.extractfile("manifest.json")
                if member is None:
                    return None
                manifest = json.loads(member.read().decode("utf-8"))
                if isinstance(manifest, list) and manifest:
                    tags = manifest[0].get("RepoTags") or []
                    if tags:
                        return str(tags[0])
        except Exception:
            return None
        return None

    def _image_exists(self, image_ref: str) -> bool:
        res = self._run(["docker", "image", "inspect", image_ref], timeout_seconds=10)
        return res.returncode == 0

    def ensure_image_loaded(self) -> str:
        tars = (
            sorted(self._config.image_dir_path.glob("*.tar"))
            if self._config.image_dir_path.exists()
            else []
        )
        if not tars:
            raise ImageNotReadyError(
                f"No offline Docker image (*.tar) found in {self._config.image_dir_path}. "
                "Place the evaluation image tar there (see environment/image/README.md), "
                "or set runtime.mode=mock for framework dry-run."
            )
        tar_path = tars[0]

        with self._image_load_lock:
            # 1. 若进程内已缓存且 Docker 中仍存在，直接复用
            if self._cached_image_ref and self._image_exists(self._cached_image_ref):
                return self._cached_image_ref

            # 2. 从 tar manifest 预读镜像 tag，若宿主机已加载过则跳过耗时 docker load
            peeked_tag = self._peek_tar_repo_tag(tar_path)
            if peeked_tag and self._image_exists(peeked_tag):
                self._cached_image_ref = peeked_tag
                return peeked_tag

            res = self._run(["docker", "load", "-i", str(tar_path)], check=True)
            for line in res.stdout.splitlines():
                if "Loaded image:" in line:
                    ref = line.split("Loaded image:", 1)[1].strip()
                    self._cached_image_ref = ref
                    return ref
                if "Loaded image ID:" in line:
                    ref = line.split("Loaded image ID:", 1)[1].strip()
                    self._cached_image_ref = ref
                    return ref
            raise ImageNotReadyError(
                f"Unable to parse loaded image tag from docker load: {res.stdout}"
            )

    def assert_skill_ready(self, skill_name: str) -> Path:
        skill_dir = self._config.skills_dir_path / skill_name
        if not _is_skill_ready(skill_dir, self._config.runtime.allow_placeholder_skills):
            raise SkillNotReadyError(
                f"Skill '{skill_name}' is missing or still a placeholder at {skill_dir}. "
                "Populate the real SKILL.md and scripts before running Docker evaluations."
            )
        return skill_dir

    def start_container(self, container_name: str, image_ref: str) -> None:
        rt = self._config.runtime
        cmd = [
            "docker",
            "run",
            "-d",
            "--name",
            container_name,
            "--cpus",
            str(rt.container_cpus),
            "--memory",
            str(rt.container_memory),
            "--pids-limit",
            str(rt.container_pids_limit),
            "--label",
            "managed-by=ci-selfhealing-eval",
            image_ref,
            "sleep",
            "infinity",
        ]
        self._run(cmd, check=True)

    def exec(
        self,
        container_name: str,
        command: list[str] | str,
        *,
        user: str | None = None,
        workdir: str = "/workspace",
        timeout_seconds: int | None = None,
    ) -> ExecResult:
        cmd = ["docker", "exec", "-w", workdir]
        if user:
            cmd.extend(["-u", user])
        cmd.append(container_name)
        if isinstance(command, str):
            cmd.extend(["bash", "-lc", command])
        else:
            cmd.extend(command)
        return self._run(cmd, timeout_seconds=timeout_seconds)

    def copy_to(self, container_name: str, host_src: Path, container_dst: str) -> None:
        self._run(["docker", "cp", str(host_src), f"{container_name}:{container_dst}"], check=True)

    def copy_from(self, container_name: str, container_src: str, host_dst: Path) -> bool:
        host_dst.parent.mkdir(parents=True, exist_ok=True)
        res = self._run(["docker", "cp", f"{container_name}:{container_src}", str(host_dst)])
        return res.returncode == 0

    def remove_container(self, container_name: str) -> None:
        self._run(["docker", "rm", "-f", container_name], timeout_seconds=30)

    def list_eval_containers(self, prefix: str = "ci-eval-") -> list[str]:
        res = self._run(
            ["docker", "ps", "-a", "--filter", f"name=^{prefix}", "--format", "{{.Names}}"],
            timeout_seconds=10,
        )
        if res.returncode != 0:
            return []
        return [line.strip() for line in res.stdout.splitlines() if line.strip()]


class MockContainerRuntime(ContainerRuntime):
    """本地文件沙箱模拟器：在镜像与 Skill 空缺阶段用于完整跑通和验证框架链路。"""

    def __init__(self, config: AppConfig, base_dir: Path | None = None) -> None:
        self._config = config
        self._base_dir = base_dir or Path(tempfile.mkdtemp(prefix="ci-eval-mock-"))
        self._containers: dict[str, Path] = {}
        self.injected_skills_history: dict[str, list[str]] = {}

    def _container_root(self, container_name: str) -> Path:
        if container_name not in self._containers:
            raise ContainerCommandError(f"Mock container not found: {container_name}")
        return self._containers[container_name]

    def _map_path(self, container_name: str, container_path: str) -> Path:
        root = self._container_root(container_name)
        rel = container_path.lstrip("/")
        return root / rel

    def is_available(self) -> bool:
        return True

    def ensure_image_loaded(self) -> str:
        return "mock/ci-eval-env:placeholder"

    def assert_skill_ready(self, skill_name: str) -> Path:
        skill_dir = self._config.skills_dir_path / skill_name
        if not skill_dir.exists():
            raise SkillNotReadyError(f"Skill directory missing: {skill_dir}")
        return skill_dir

    def start_container(self, container_name: str, image_ref: str) -> None:
        root = self._base_dir / container_name
        (root / "workspace" / "fix_output").mkdir(parents=True, exist_ok=True)
        (root / "workspace" / "eval_output").mkdir(parents=True, exist_ok=True)
        (root / "home" / "codeagent" / ".cac" / "skills").mkdir(parents=True, exist_ok=True)
        self._containers[container_name] = root
        self.injected_skills_history[container_name] = []

    def copy_to(self, container_name: str, host_src: Path, container_dst: str) -> None:
        dst = self._map_path(container_name, container_dst)
        if "/skills/" in container_dst:
            skill_name = Path(container_dst).name
            self.injected_skills_history.setdefault(container_name, []).append(skill_name)
        if host_src.is_dir():
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(host_src, dst)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(host_src, dst)

    def copy_from(self, container_name: str, container_src: str, host_dst: Path) -> bool:
        src = self._map_path(container_name, container_src)
        if not src.exists():
            return False
        host_dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            if host_dst.exists():
                shutil.rmtree(host_dst)
            shutil.copytree(src, host_dst)
        else:
            shutil.copy2(src, host_dst)
        return True

    def exec(
        self,
        container_name: str,
        command: list[str] | str,
        *,
        user: str | None = None,
        workdir: str = "/workspace",
        timeout_seconds: int | None = None,
    ) -> ExecResult:
        cmd_str = command if isinstance(command, str) else " ".join(command)
        root = self._container_root(container_name)
        ws = root / "workspace"
        project_dir = ws / "project"

        # 模拟 reproduce.sh 执行：修复前失败（退出码 1），修复后通过（退出码 0）
        if "reproduce.sh" in cmd_str and "/patch-consistency-eval" not in cmd_str:
            fixed_marker = project_dir / "src" / "app.py"
            is_fixed = fixed_marker.exists() and "FIXED" in fixed_marker.read_text(encoding="utf-8")
            log_file = ws / "error.log"
            if is_fixed:
                log_file.write_text("[MOCK BUILD] SUCCESS\n", encoding="utf-8")
                return ExecResult(returncode=0, stdout="[MOCK BUILD] SUCCESS\n")
            log_file.write_text(
                "[MOCK BUILD] ERROR: compilation failed in src/app.py\n", encoding="utf-8"
            )
            return ExecResult(returncode=1, stderr="[MOCK BUILD] ERROR\n")

        # 模拟修复技能 /ci-self-healing
        if "/ci-self-healing" in cmd_str:
            src_file = project_dir / "src" / "app.py"
            src_file.parent.mkdir(parents=True, exist_ok=True)
            src_file.write_text("def main():\n    return 'FIXED'\n", encoding="utf-8")
            debug_log = ws / "fix_output" / "debug.log"
            debug_log.write_text(
                "\n".join(
                    [
                        "2026-12-29T10:00:00Z [SKILL_START] ci-self-healing",
                        json.dumps(
                            {
                                "event": "api_call",
                                "source": "agent_turn",
                                "input_tokens": 1200,
                                "output_tokens": 300,
                                "cache_read_tokens": 4000,
                                "cache_write_tokens": 100,
                            }
                        ),
                        json.dumps({"event": "tool_call", "tool": "bash", "command": "pytest -q"}),
                        json.dumps(
                            {
                                "event": "api_call",
                                "source": "agent_turn",
                                "input_tokens": 800,
                                "output_tokens": 200,
                                "cache_read_tokens": 2000,
                                "cache_write_tokens": 0,
                            }
                        ),
                        "2026-12-29T10:00:05Z [SKILL_END] ci-self-healing",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            (ws / "fix_output" / "analysis-fix.md").write_text(
                "# Mock Fix Analysis\nFixed compilation issue in src/app.py.\n",
                encoding="utf-8",
            )
            return ExecResult(returncode=0, stdout="Mock repair completed")

        # 模拟评估技能 /patch-consistency-eval
        if "/patch-consistency-eval" in cmd_str:
            eval_dir = ws / "eval_output"
            eval_dir.mkdir(parents=True, exist_ok=True)
            eval_json = {
                "verdict": "CONSISTENT",
                "score": 92.5,
                "acceptance_result": "CONSISTENT (92.5/100)",
                "acceptance_item_results": [
                    {"step": "1", "dimension": "门禁复现", "score": "100.0%", "status": "PASS"},
                    {"step": "2", "dimension": "修复质量", "score": "85.0%", "status": "PASS"},
                ],
            }
            (eval_dir / "patch_consistency.json").write_text(
                json.dumps(eval_json, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            (eval_dir / "patch_consistency.md").write_text(
                "# Patch Consistency Report\n\nVerdict: CONSISTENT (92.5/100)\n",
                encoding="utf-8",
            )
            (eval_dir / "eval_debug.log").write_text("Mock evaluation ok\n", encoding="utf-8")
            return ExecResult(returncode=0, stdout="Mock evaluation completed")

        # 模拟补丁生成（在宿主机 mock 目录直接执行 git 命令）
        if "git diff" in cmd_str and project_dir.exists():
            fail_commit = ""
            if (ws / "fail_commit.txt").exists():
                fail_commit = (ws / "fail_commit.txt").read_text(encoding="utf-8").strip()
            proc_add = subprocess.run(
                ["git", "add", "-A"], cwd=project_dir, capture_output=True, text=True
            )
            if proc_add.returncode != 0:
                return ExecResult(returncode=proc_add.returncode, stderr=proc_add.stderr)
            diff_target = fail_commit or "HEAD"
            proc_diff = subprocess.run(
                ["git", "diff", "--cached", diff_target],
                cwd=project_dir,
                capture_output=True,
                text=True,
            )
            patch_path = ws / "fix_output" / "ai_fix.patch"
            patch_path.write_text(proc_diff.stdout, encoding="utf-8")
            subprocess.run(["git", "reset"], cwd=project_dir, capture_output=True, text=True)
            return ExecResult(returncode=0, stdout=proc_diff.stdout)

        # 模拟应用补丁
        if "git apply" in cmd_str and project_dir.exists():
            patch_file = ws / "fix_output" / "ai_fix.patch"
            if patch_file.exists() and patch_file.read_text(encoding="utf-8").strip():
                proc = subprocess.run(
                    ["git", "apply", str(patch_file)],
                    cwd=project_dir,
                    capture_output=True,
                    text=True,
                )
                return ExecResult(
                    returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr
                )
            return ExecResult(returncode=0)

        return ExecResult(returncode=0, stdout="ok")

    def remove_container(self, container_name: str) -> None:
        root = self._containers.pop(container_name, None)
        if root and root.exists():
            shutil.rmtree(root, ignore_errors=True)

    def list_eval_containers(self, prefix: str = "ci-eval-") -> list[str]:
        return [name for name in self._containers if name.startswith(prefix)]


def create_container_runtime(config: AppConfig) -> ContainerRuntime:
    mode = config.runtime.mode.lower()
    if mode == "mock":
        return MockContainerRuntime(config)
    if mode == "docker":
        return DockerCLIRuntime(config)
    raise ValueError(f"Unsupported runtime.mode: {config.runtime.mode}")
