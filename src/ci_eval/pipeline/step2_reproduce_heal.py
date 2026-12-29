"""Step 2：复现失败 + AI 修复。

关键重构改进：
1. 显式记录确定性指标 `reproduce_failed_before_fix`（复现脚本在修复前是否确实以非 0 退出）。
2. 生成 `ai_fix.patch` 时以 Step 0 锁定的 `fail_commit` 为基准执行 `git diff --cached`，
   彻底避免 AI 在容器内自行 `git commit` 导致 `git diff HEAD` 变空的陷阱。
3. 清理常见构建产物后再打包补丁，且每段完成立即拷回宿主机防丢。
4. AI 修复超时不视为任务失败，标记 `codeagent_timed_out=True` 并继续提取已有改动。
"""

from __future__ import annotations

import shlex

from ci_eval.pipeline.context import PipelineContext, StepResult

_COMMON_BUILD_ARTIFACTS = (
    "target",
    "build",
    "dist",
    ".gradle",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
)


def run_step2_reproduce_heal(ctx: PipelineContext) -> StepResult:
    if not ctx.container_started:
        return StepResult.fail(
            "Evaluation container is not running (did you set skip_env_setup=true?)",
            error_type="ContainerNotRunningError",
        )

    if not ctx.project_dir.exists() or not ctx.reproduce_sh_path.exists():
        return StepResult.fail("Missing project/ or reproduce.sh from step 0")

    # 1. 拷贝代码快照、复现脚本与基准 commit 文件入容器
    ctx.runtime.copy_to(ctx.container_name, ctx.project_dir, "/workspace/project")
    ctx.runtime.copy_to(ctx.container_name, ctx.reproduce_sh_path, "/workspace/reproduce.sh")
    if ctx.fail_commit_path.exists():
        ctx.runtime.copy_to(ctx.container_name, ctx.fail_commit_path, "/workspace/fail_commit.txt")

    ctx.runtime.exec(
        ctx.container_name,
        "chmod +x /workspace/reproduce.sh && "
        "chown -R codeagent:codeagent /workspace 2>/dev/null || true",
        workdir="/workspace",
    )

    # 2. 运行复现脚本（失败是预期输入，不视为任务失败）
    repro_res = ctx.runtime.exec(
        ctx.container_name,
        "bash /workspace/reproduce.sh > /workspace/error.log 2>&1",
        user="codeagent",
        workdir="/workspace",
        timeout_seconds=min(ctx.config.timeouts.step2_reproduce_heal_seconds, 1800),
    )
    ctx.reproduce_failed_before_fix = repro_res.returncode != 0
    ctx.runtime.copy_from(ctx.container_name, "/workspace/error.log", ctx.error_log_path)

    # 3. 调用修复技能 /ci-self-healing
    repair_cmd = (
        "codeagent --print --skip-safe-check "
        "--debug-file /workspace/fix_output/debug.log "
        "--dangerously-skip-permissions "
        '"/ci-self-healing /workspace/project /workspace/fix_output"'
    )
    heal_res = ctx.runtime.exec(
        ctx.container_name,
        repair_cmd,
        user="codeagent",
        workdir="/workspace",
        timeout_seconds=ctx.config.timeouts.step2_reproduce_heal_seconds,
    )
    ctx.repair_timed_out = heal_res.timed_out

    # 立即拷回修复日志与分析文档防丢
    ctx.runtime.copy_from(ctx.container_name, "/workspace/fix_output/debug.log", ctx.debug_log_path)
    ctx.runtime.copy_from(
        ctx.container_name, "/workspace/fix_output/analysis-fix.md", ctx.analysis_fix_md_path
    )

    # 4. 安全清理未跟踪的构建产物（绝不误删仓库已跟踪的 build/dist 等目录），
    #    然后基于 fail_commit（而非易漂移的 HEAD）生成 ai_fix.patch
    fail_commit = ctx.fail_commit or "HEAD"
    cleanup_cmds = " && ".join(
        f"(git ls-files --error-unmatch {shlex.quote(p)} >/dev/null 2>&1 "
        f"|| rm -rf {shlex.quote(p)})"
        for p in _COMMON_BUILD_ARTIFACTS
    )
    diff_script = (
        "cd /workspace/project && "
        "git clean -fdX >/dev/null 2>&1 || true && "
        f"{cleanup_cmds} && "
        "git add -A && "
        f"git diff --cached {shlex.quote(fail_commit)} > /workspace/fix_output/ai_fix.patch && "
        "git reset --quiet"
    )
    diff_res = ctx.runtime.exec(
        ctx.container_name,
        diff_script,
        user="codeagent",
        workdir="/workspace",
        timeout_seconds=120,
    )
    ctx.runtime.copy_from(
        ctx.container_name, "/workspace/fix_output/ai_fix.patch", ctx.ai_fix_patch_path
    )

    if not ctx.ai_fix_patch_path.exists():
        return StepResult.fail(
            f"Failed to generate ai_fix.patch (git diff exit={diff_res.returncode})"
        )

    return StepResult.success(
        timed_out=heal_res.timed_out,
        reproduce_exit_code=repro_res.returncode,
        reproduce_failed_before_fix=ctx.reproduce_failed_before_fix,
        codeagent_exit_code=heal_res.returncode,
        codeagent_timed_out=heal_res.timed_out,
        fail_commit=fail_commit,
    )
