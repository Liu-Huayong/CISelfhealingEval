"""Step 3：补丁一致性评估。

关键重构改进：
1. **延迟注入**：仅在 Step 3 才校验并注入 `patch-consistency-eval` 技能。
2. **支持干净评估容器（clean_eval_container=True）**：
   避免 Step 2 脏容器内的残留副作用污染门禁复现和评估结果；并在干净容器内做一次确定性的
   `git apply ai_fix.patch && bash reproduce.sh` 校验，记录客观硬指标 `build_passed_after_fix`。
"""

from __future__ import annotations

import shlex

from ci_eval.pipeline.context import PipelineContext, StepResult
from ci_eval.runtime.container import EVAL_SKILL_NAME, SkillNotReadyError


def run_step3_patch_eval(ctx: PipelineContext) -> StepResult:
    if not ctx.ai_fix_patch_path.exists() or not ctx.golden_patch_path.exists():
        return StepResult.fail("Missing ai_fix.patch or golden.patch required for evaluation")

    try:
        eval_skill_dir = ctx.runtime.assert_skill_ready(EVAL_SKILL_NAME)
    except SkillNotReadyError as exc:
        return StepResult.fail(str(exc), error_type=type(exc).__name__)

    use_clean_container = ctx.config.runtime.clean_eval_container and bool(ctx.image_ref)
    target_container = ctx.container_name

    if use_clean_container:
        eval_container = f"{ctx.container_name}-eval"
        ctx.eval_container_name = eval_container
        assert ctx.image_ref is not None
        ctx.runtime.start_container(eval_container, ctx.image_ref)
        ctx.runtime.exec(
            eval_container,
            "mkdir -p /workspace/fix_output /workspace/eval_output /home/codeagent/.cac/skills",
            workdir="/",
        )
        if ctx.config.settings_file_path.exists():
            ctx.runtime.copy_to(
                eval_container,
                ctx.config.settings_file_path,
                "/home/codeagent/.cac/settings.json",
            )
        ctx.runtime.copy_to(eval_container, ctx.project_dir, "/workspace/project")
        ctx.runtime.copy_to(
            eval_container, ctx.ai_fix_patch_path, "/workspace/fix_output/ai_fix.patch"
        )
        if ctx.error_log_path.exists():
            ctx.runtime.copy_to(eval_container, ctx.error_log_path, "/workspace/error.log")
        target_container = eval_container
    elif not ctx.container_started:
        return StepResult.fail(
            "Evaluation container is not running", error_type="ContainerNotRunningError"
        )

    # 拷贝 golden.patch 与 reproduce.sh 入评估容器，并先修复权限归属再执行门禁脚本
    ctx.runtime.copy_to(target_container, ctx.golden_patch_path, "/workspace/golden.patch")
    ctx.runtime.copy_to(target_container, ctx.reproduce_sh_path, "/workspace/reproduce.sh")
    ctx.runtime.exec(
        target_container,
        "chmod +x /workspace/reproduce.sh && "
        "chown -R codeagent:codeagent /workspace /home/codeagent/.cac 2>/dev/null || true",
        workdir="/",
    )

    # 确定性门禁校验：在干净快照上应用 AI 补丁并重跑 reproduce.sh，记录客观通过率
    if use_clean_container:
        apply_res = ctx.runtime.exec(
            target_container,
            "cd /workspace/project && "
            "test -s /workspace/fix_output/ai_fix.patch && "
            "git apply /workspace/fix_output/ai_fix.patch",
            user="codeagent",
            workdir="/workspace",
            timeout_seconds=60,
        )
        if apply_res.returncode == 0:
            gate_res = ctx.runtime.exec(
                target_container,
                "bash /workspace/reproduce.sh > /workspace/eval_output/post_fix_build.log 2>&1",
                user="codeagent",
                workdir="/workspace",
                timeout_seconds=min(ctx.config.timeouts.step3_patch_eval_seconds, 1800),
            )
            ctx.build_passed_after_fix = gate_res.returncode == 0
            # 恢复干净源码根，再交给评估技能处理
            ctx.runtime.exec(
                target_container,
                "cd /workspace/project && git checkout -- . && git clean -fd",
                user="codeagent",
                workdir="/workspace",
            )
        else:
            ctx.build_passed_after_fix = False

    # 此时才注入评估技能 patch-consistency-eval，并确保技能目录归属 codeagent
    ctx.runtime.copy_to(
        target_container,
        eval_skill_dir,
        f"/home/codeagent/.cac/skills/{EVAL_SKILL_NAME}",
    )
    ctx.runtime.exec(
        target_container,
        "chown -R codeagent:codeagent /home/codeagent/.cac/skills 2>/dev/null || true",
        workdir="/",
    )

    fail_commit_arg = f"--fail-commit {shlex.quote(ctx.fail_commit)}" if ctx.fail_commit else ""
    eval_prompt = (
        "/patch-consistency-eval "
        "/workspace/fix_output/ai_fix.patch /workspace/golden.patch "
        "--build-log /workspace/error.log "
        "--source-root /workspace/project "
        "--reproduce-sh /workspace/reproduce.sh "
        f"{fail_commit_arg} "
        "-o /workspace/eval_output/patch_consistency.md --json"
    )
    eval_cmd = (
        "codeagent --print --skip-safe-check "
        "--debug-file /workspace/eval_output/eval_debug.log "
        "--dangerously-skip-permissions "
        f"{shlex.quote(eval_prompt)}"
    )

    eval_res = ctx.runtime.exec(
        target_container,
        eval_cmd,
        user="codeagent",
        workdir="/workspace",
        timeout_seconds=ctx.config.timeouts.step3_patch_eval_seconds,
    )

    ctx.runtime.copy_from(
        target_container, "/workspace/eval_output/patch_consistency.md", ctx.eval_md_path
    )
    ctx.runtime.copy_from(
        target_container, "/workspace/eval_output/patch_consistency.json", ctx.eval_json_path
    )
    ctx.runtime.copy_from(
        target_container, "/workspace/eval_output/eval_debug.log", ctx.eval_debug_log_path
    )

    if not ctx.eval_md_path.exists() or ctx.eval_md_path.stat().st_size == 0:
        reason = "evaluation timed out" if eval_res.timed_out else f"exit={eval_res.returncode}"
        return StepResult.fail(
            f"patch_consistency.md was not produced ({reason})",
            eval_exit_code=eval_res.returncode,
            eval_timed_out=eval_res.timed_out,
        )

    return StepResult.success(
        eval_exit_code=eval_res.returncode,
        eval_timed_out=eval_res.timed_out,
        clean_eval_container=use_clean_container,
        build_passed_after_fix=ctx.build_passed_after_fix,
    )
