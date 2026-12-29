"""Step 1：环境准备。

职责：
1. 检查并加载离线评测镜像（缺失时抛出清晰的 ImageNotReadyError）。
2. 检查修复技能 ci-self-healing 就绪状态（仍为占位时抛出 SkillNotReadyError）。
3. 启动隔离评测容器 ci-eval-<task.id>，准备工作目录与运行用户归属。
4. **仅注入**修复技能 ci-self-healing 与 settings.json（严禁提前注入评估技能！）。
"""

from __future__ import annotations

from ci_eval.pipeline.context import PipelineContext, StepResult
from ci_eval.runtime.container import (
    REPAIR_SKILL_NAME,
    ContainerCommandError,
    ImageNotReadyError,
    SkillNotReadyError,
)


def run_step1_env_setup(ctx: PipelineContext) -> StepResult:
    if ctx.task.skip_env_setup:
        return StepResult.success(skipped=True, reason="skip_env_setup=true (debug only)")

    try:
        image_ref = ctx.runtime.ensure_image_loaded()
        repair_skill_dir = ctx.runtime.assert_skill_ready(REPAIR_SKILL_NAME)
    except (ImageNotReadyError, SkillNotReadyError) as exc:
        return StepResult.fail(str(exc), error_type=type(exc).__name__)
    except Exception as exc:
        return StepResult.fail(f"Environment preflight failed: {exc}")

    ctx.image_ref = image_ref
    try:
        ctx.runtime.start_container(ctx.container_name, image_ref)
        ctx.container_started = True

        # 准备工作目录与技能目录（确保权限归属 codeagent）
        ctx.runtime.exec(
            ctx.container_name,
            "mkdir -p /workspace/fix_output /workspace/eval_output /home/codeagent/.cac/skills",
            workdir="/",
        )

        # 仅注入修复技能 ci-self-healing（严禁提前注入 patch-consistency-eval）
        ctx.runtime.copy_to(
            ctx.container_name,
            repair_skill_dir,
            f"/home/codeagent/.cac/skills/{REPAIR_SKILL_NAME}",
        )

        if ctx.config.settings_file_path.exists():
            ctx.runtime.copy_to(
                ctx.container_name,
                ctx.config.settings_file_path,
                "/home/codeagent/.cac/settings.json",
            )

        ctx.runtime.exec(
            ctx.container_name,
            "chown -R codeagent:codeagent /workspace /home/codeagent/.cac 2>/dev/null || true",
            workdir="/",
        )
    except ContainerCommandError as exc:
        return StepResult.fail(str(exc), error_type="ContainerSetupError")
    except Exception as exc:
        return StepResult.fail(f"Unexpected error in step 1: {exc}")

    return StepResult.success(
        image_ref=image_ref,
        container_name=ctx.container_name,
        injected_skills=[REPAIR_SKILL_NAME],
    )
