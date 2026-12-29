"""5 阶段流水线核心行为测试：
1. 延迟注入保证（Step 1 绝不注入 patch-consistency-eval）；
2. 干净评估容器隔离与确定性门禁（reproduce_failed_before_fix / build_passed_after_fix）；
3. Docker 模式下镜像/Skill 缺失时返回清晰预检错误；
4. 终态后主容器与评估容器全部被清理。
"""

from __future__ import annotations

import uuid

from ci_eval.config import AppConfig
from ci_eval.domain.models import EvalTask, StepName
from ci_eval.pipeline.runner import PipelineRunner
from ci_eval.pipeline.step0_material import render_reproduce_script
from ci_eval.runtime.container import (
    EVAL_SKILL_NAME,
    REPAIR_SKILL_NAME,
    DockerCLIRuntime,
    MockContainerRuntime,
)
from ci_eval.service.app import ServiceContainer


def test_pipeline_strict_skill_injection_isolation_and_cleanup(
    service_container: ServiceContainer,
) -> None:
    sample = service_container.repo.get_sample("demo/compile-error-001")
    assert sample is not None
    task = EvalTask(id=str(uuid.uuid4()), dataset_sample_id=sample.id)
    service_container.repo.create_task(task)

    runtime = service_container.runtime
    assert isinstance(runtime, MockContainerRuntime)
    runner = PipelineRunner(service_container.config, runtime)
    res = runner.run(sample=sample, task=task)

    assert res.ok is True
    assert res.metrics is not None
    assert res.metrics.reproduce_failed_before_fix is True
    assert res.metrics.build_passed_after_fix is True

    # 关键安全约束验证：主修复容器只注入了修复技能，从未注入评估技能
    assert runtime.injected_skills_history[task.container_name] == [REPAIR_SKILL_NAME]
    assert runtime.injected_skills_history[f"{task.container_name}-eval"] == [EVAL_SKILL_NAME]

    # 容器必清理验证
    assert runtime.list_eval_containers() == []

    # 目录整理与临时文件清理验证
    work_dir = service_container.config.evaluations_dir_path / sample.safe_id / task.id
    assert (work_dir / "project").is_dir()
    assert (work_dir / "golden.patch").is_file()
    assert (work_dir / "reproduce.sh").is_file()
    assert (work_dir / "diagnostic.json").is_file()
    assert (work_dir / "result").is_dir()
    assert (work_dir / "analysis_report" / "ai_fix.patch").is_file()
    # 根目录临时文件已被清理
    assert not (work_dir / "ai_fix.patch").exists()
    assert not (work_dir / "debug.log").exists()


def test_docker_mode_fails_cleanly_when_image_missing(mock_config: AppConfig) -> None:
    mock_config.runtime.mode = "docker"
    docker_runtime = DockerCLIRuntime(mock_config)
    runner = PipelineRunner(mock_config, docker_runtime)

    # 先放入本地快照缓存让 Step 0 通过，验证 Step 1 准确报 ImageNotReadyError
    from ci_eval.storage.repository import parse_tasks_jsonl

    sample = parse_tasks_jsonl(mock_config.tasks_jsonl_path)[0]
    cache_dir = mock_config.snapshot_cache_dir_path / sample.safe_id / sample.commit_hash
    (cache_dir / "project").mkdir(parents=True)
    (cache_dir / "golden.patch").write_text("", encoding="utf-8")

    task = EvalTask(id=str(uuid.uuid4()), dataset_sample_id=sample.id)
    res = runner.run(sample=sample, task=task)

    assert res.ok is False
    assert res.failed_step == StepName.STEP_1
    assert res.error_type == "ImageNotReadyError"
    assert "environment/image" in (res.error_message or "")


def test_render_reproduce_script_supports_phases_and_auto_env() -> None:
    script = render_reproduce_script(
        {
            "env": {"JAVA_HOME": "auto", "CI": "true"},
            "phases": [
                {
                    "name": "build",
                    "working_dir": "submod",
                    "pre_build_steps": ["echo prep"],
                    "build_commands": ["mvn test"],
                }
            ],
        }
    )
    assert "JAVA_HOME" in script
    assert "export CI=true" in script
    assert "mvn test" in script
    assert "submod" in script


def test_render_reproduce_script_rejects_invalid_env_var_name() -> None:
    import pytest

    with pytest.raises(ValueError, match="Invalid environment variable name"):
        render_reproduce_script({"env": {"BAD;rm -rf /": "1"}, "build_commands": ["echo ok"]})


def test_docker_peek_tar_repo_tag_avoids_redundant_load(tmp_path) -> None:
    import io
    import json
    import tarfile

    tar_path = tmp_path / "img.tar"
    manifest = json.dumps([{"RepoTags": ["ci-eval-env:v1.0"]}]).encode("utf-8")
    with tarfile.open(tar_path, "w") as tf:
        info = tarfile.TarInfo("manifest.json")
        info.size = len(manifest)
        tf.addfile(info, io.BytesIO(manifest))

    assert DockerCLIRuntime._peek_tar_repo_tag(tar_path) == "ci-eval-env:v1.0"
