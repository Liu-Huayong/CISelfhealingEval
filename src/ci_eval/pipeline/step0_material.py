"""Step 0：获取复现材料。

职责：
1. 生成 `task.json` 与可执行 `reproduce.sh`（支持单阶段与多 phases 格式、auto 环境探测）。
2. 优先从本地离线快照缓存（data/snapshots/<safe_sample_id>/<commit_hash>/）复用，
   既实现真正的离线可复现，又避免同一样本重复 clone。
3. 在 runtime.mode=mock 时自动构造一个真实的微型 Git 仓库与 golden.patch，
   便于在无内网代码托管环境、无镜像/Skill 时跑通全链路测试。
"""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
from typing import Any

from ci_eval.pipeline.context import PipelineContext, StepResult

_VALID_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def render_reproduce_script(reproduce_build: dict[str, Any]) -> str:
    """将 tasks.jsonl 中的 reproduce_build 结构编译为 bash 复现脚本 reproduce.sh。"""
    lines: list[str] = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        "",
        'PROJECT_ROOT="${PROJECT_ROOT:-/workspace/project}"',
        'cd "$PROJECT_ROOT"',
        "",
    ]

    def _emit_env(env_map: dict[str, Any] | None) -> None:
        if not env_map:
            return
        for key, val in env_map.items():
            if not _VALID_ENV_KEY.match(str(key)):
                raise ValueError(f"Invalid environment variable name in reproduce_build: {key!r}")
            if str(val).lower() == "auto":
                if key == "JAVA_HOME":
                    lines.append(
                        'if [ -z "${JAVA_HOME:-}" ] && command -v javac >/dev/null 2>&1; then'
                    )
                    lines.append(
                        '  export JAVA_HOME="$(dirname "$(dirname '
                        '"$(readlink -f "$(command -v javac)")")")"'
                    )
                    lines.append("fi")
                else:
                    lines.append(f"# auto-detected env placeholder: {key}")
            else:
                lines.append(f"export {key}={shlex.quote(str(val))}")
        lines.append("")

    def _emit_phase(phase: dict[str, Any], index: int | None = None) -> None:
        if index is not None:
            name = phase.get("name") or f"phase_{index}"
            lines.append(f"echo '=== Running {name} ==='")
        _emit_env(phase.get("env"))
        working_dir = phase.get("working_dir")
        if working_dir:
            lines.append(f'cd "$PROJECT_ROOT"/{shlex.quote(str(working_dir).lstrip("/"))}')
        for step_cmd in phase.get("pre_build_steps") or []:
            lines.append(str(step_cmd))
        for build_cmd in phase.get("build_commands") or []:
            lines.append(str(build_cmd))
        if working_dir:
            lines.append('cd "$PROJECT_ROOT"')
        lines.append("")

    phases = reproduce_build.get("phases")
    if isinstance(phases, list) and phases:
        _emit_env(reproduce_build.get("env"))
        for idx, phase in enumerate(phases, start=1):
            if isinstance(phase, dict):
                _emit_phase(phase, index=idx)
    else:
        _emit_phase(reproduce_build)

    return "\n".join(lines).rstrip() + "\n"


def _init_mock_repository(ctx: PipelineContext) -> tuple[str, str]:
    """在 mock 模式下初始化一个真实 Git 仓库快照，并返回 (fail_commit, golden_patch)。"""
    repo_dir = ctx.project_dir
    if repo_dir.exists():
        shutil.rmtree(repo_dir)
    repo_dir.mkdir(parents=True, exist_ok=True)

    def _git(*args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    _git("init", "-b", "main")
    _git("config", "user.name", "ci-eval")
    _git("config", "user.email", "ci-eval@example.com")

    src_file = repo_dir / "src" / "app.py"
    src_file.parent.mkdir(parents=True, exist_ok=True)
    src_file.write_text("def main():\n    return 'BROKEN'\n", encoding="utf-8")
    _git("add", "-A")
    _git("commit", "-m", "failing commit")
    fail_sha = _git("rev-parse", "HEAD")

    # 临时生成参考补丁，再回退到 fail_commit
    src_file.write_text("def main():\n    return 'FIXED'\n", encoding="utf-8")
    golden_patch = _git("diff")
    _git("checkout", "--", ".")
    return fail_sha, golden_patch


def _try_restore_from_snapshot_cache(ctx: PipelineContext) -> bool:
    """尝试从本地离线快照目录恢复 project/、golden.patch 与 fail_commit.txt。"""
    cache_dir = ctx.config.snapshot_cache_dir_path / ctx.sample.safe_id / ctx.sample.commit_hash
    cached_project = cache_dir / "project"
    cached_golden = cache_dir / "golden.patch"
    if not (cached_project.exists() and cached_golden.exists()):
        return False

    if ctx.project_dir.exists():
        shutil.rmtree(ctx.project_dir)
    shutil.copytree(cached_project, ctx.project_dir)
    shutil.copy2(cached_golden, ctx.golden_patch_path)

    cached_sha = cache_dir / "fail_commit.txt"
    fail_sha = (
        cached_sha.read_text(encoding="utf-8").strip()
        if cached_sha.exists()
        else ctx.sample.commit_hash
    )
    ctx.fail_commit_path.write_text(f"{fail_sha}\n", encoding="utf-8")
    ctx.fail_commit = fail_sha
    return True


def _clone_from_remote(ctx: PipelineContext) -> StepResult:
    """从远端代码仓库克隆失败 commit 并准备 golden.patch（无离线缓存时的标准路径）。"""
    repo_url = ctx.sample.repo_url
    commit_hash = ctx.sample.commit_hash
    if not repo_url or not commit_hash:
        return StepResult.fail("Missing repo_url or commit_hash in dataset_sample")

    if ctx.project_dir.exists():
        shutil.rmtree(ctx.project_dir)

    clone_proc = subprocess.run(
        ["git", "clone", repo_url, str(ctx.project_dir)],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    if clone_proc.returncode != 0:
        return StepResult.fail(
            f"git clone failed ({clone_proc.returncode}): {clone_proc.stderr.strip()[:400]}"
        )

    head_proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ctx.project_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else ""

    checkout_proc = subprocess.run(
        ["git", "checkout", commit_hash],
        cwd=ctx.project_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    if checkout_proc.returncode != 0:
        return StepResult.fail(
            f"git checkout {commit_hash} failed: {checkout_proc.stderr.strip()[:400]}"
        )

    fail_sha_proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ctx.project_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    fail_sha = fail_sha_proc.stdout.strip() or commit_hash

    # 生成参考补丁（默认 diff fail_commit -> head_sha；若有更精确成功 commit 可由外部快照注入）
    golden_diff = ""
    if head_sha and head_sha != fail_sha:
        diff_proc = subprocess.run(
            ["git", "diff", fail_sha, head_sha],
            cwd=ctx.project_dir,
            capture_output=True,
            text=True,
            check=False,
        )
        if diff_proc.returncode == 0:
            golden_diff = diff_proc.stdout

    # 去除远端依赖，防止容器内 AI 通过 git remote/fetch 偷看答案
    subprocess.run(
        ["git", "remote", "remove", "origin"],
        cwd=ctx.project_dir,
        capture_output=True,
        text=True,
        check=False,
    )

    ctx.golden_patch_path.write_text(golden_diff, encoding="utf-8")
    ctx.fail_commit_path.write_text(f"{fail_sha}\n", encoding="utf-8")
    ctx.fail_commit = fail_sha
    return StepResult.success(fail_commit=fail_sha, source="remote_git")


def run_step0_material(ctx: PipelineContext) -> StepResult:
    """执行 Step 0：准备 task.json、reproduce.sh、project/、golden.patch、fail_commit.txt。"""
    # 1. 落盘 task.json 与 reproduce.sh
    ctx.task_json_path.write_text(
        json.dumps(ctx.sample.to_task_json(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    script_content = render_reproduce_script(ctx.sample.reproduce_build)
    ctx.reproduce_sh_path.write_text(script_content, encoding="utf-8")
    ctx.reproduce_sh_path.chmod(0o755)

    # 2. 若当前工作目录已具备全部材料，幂等跳过
    if (
        ctx.project_dir.exists()
        and ctx.golden_patch_path.exists()
        and ctx.fail_commit_path.exists()
    ):
        ctx.fail_commit = ctx.fail_commit_path.read_text(encoding="utf-8").strip()
        return StepResult.success(fail_commit=ctx.fail_commit, source="existing_workdir")

    # 3. 优先使用离线快照缓存
    if _try_restore_from_snapshot_cache(ctx):
        return StepResult.success(fail_commit=ctx.fail_commit, source="snapshot_cache")

    # 4. Mock 模式下自动构造真实微型 Git 仓库
    if ctx.config.runtime.mode.lower() == "mock":
        fail_sha, golden_patch = _init_mock_repository(ctx)
        ctx.golden_patch_path.write_text(golden_patch, encoding="utf-8")
        ctx.fail_commit_path.write_text(f"{fail_sha}\n", encoding="utf-8")
        ctx.fail_commit = fail_sha
        return StepResult.success(fail_commit=fail_sha, source="mock_repo")

    # 5. 生产回退：从远端克隆并剥离 remote
    return _clone_from_remote(ctx)
