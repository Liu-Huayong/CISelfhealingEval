"""HTTP 接口全契约测试（覆盖 v3.0 全部单任务契约 + v4.0 批次与取消接口）。"""

from __future__ import annotations

import uuid

from fastapi.testclient import TestClient

from ci_eval.service.app import ServiceContainer


def test_health_endpoint_reports_readiness(api_app) -> None:
    client = TestClient(api_app)
    resp = client.get("/api/v1/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "healthy"
    assert body["docker"] is True
    assert body["redis"] is True
    assert body["database"] is True
    # 当前未放入离线镜像与真实 skill，应明确暴露待补齐清单
    assert body["readiness"]["image_ready"] is False
    assert body["readiness"]["skills_ready"]["ci-self-healing"] is False
    assert body["readiness"]["skills_ready"]["patch-consistency-eval"] is False
    assert len(body["readiness"]["missing_assets"]) == 3


def test_single_evaluation_lifecycle_and_v3_contract(
    api_app, service_container: ServiceContainer
) -> None:
    client = TestClient(api_app)

    # 1. 不存在样本 -> 404 TaskNotFound
    resp_404 = client.post("/api/v1/evaluations", json={"task_id": "non/existent"})
    assert resp_404.status_code == 404
    assert resp_404.json()["detail"]["type"] == "TaskNotFound"

    # 2. 非法 UUID -> 400 InvalidId；不存在 UUID -> 404 EvaluationNotFound
    assert client.get("/api/v1/evaluations/not-a-uuid").status_code == 400
    assert client.get(f"/api/v1/evaluations/{uuid.uuid4()}").status_code == 404

    # 3. 同一评测项触发两次 -> 两个独立任务，queued 时可见 queue_position 与 category
    r1 = client.post("/api/v1/evaluations", json={"task_id": "demo/compile-error-001"})
    r2 = client.post("/api/v1/evaluations", json={"task_id": "demo/compile-error-001"})
    assert r1.status_code == 202
    assert r2.status_code == 202
    id1, id2 = r1.json()["id"], r2.json()["id"]
    assert id1 != id2
    assert r1.json()["poll_url"] == f"/api/v1/evaluations/{id1}"

    q1 = client.get(f"/api/v1/evaluations/{id1}").json()
    q2 = client.get(f"/api/v1/evaluations/{id2}").json()
    assert q1["status"] == "queued"
    assert q1["queue_position"] == 0
    assert q2["queue_position"] == 1
    assert q1["category"] == "源码编译错误"
    assert q1["subcategory"] == "符号缺失"
    assert q1["metrics"] is None

    # 4. 执行 Worker（Mock 容器跑通 Step 0 -> Step 4）
    service_container.worker.execute_task(id1)
    done = client.get(f"/api/v1/evaluations/{id1}").json()
    assert done["status"] == "success"
    assert done["category"] == "源码编译错误"
    assert done["progress"]["completed"] == 5
    assert done["progress"]["step_name"] == "完成"
    assert all(s["status"] == "done" for s in done["progress"]["steps"])

    # 验证 17 项核心指标齐全
    m = done["metrics"]
    assert m["repair_result"]["verdict"] == "CONSISTENT"
    assert m["repair_result"]["score"] == 92.5
    assert m["repair_result"]["patch_added_lines"] == 1
    assert m["repair_result"]["patch_deleted_lines"] == 1
    assert m["repair_result"]["patch_changed_lines"] == 2
    assert m["token_usage"]["input_tokens"] == 2000
    assert m["token_usage"]["output_tokens"] == 500
    assert m["token_usage"]["total_tokens"] == 2500
    assert m["token_usage"]["cache_read_tokens"] == 6000
    assert m["token_usage"]["avg_input_tokens_per_round"] == 1000
    assert m["execution_process"]["interaction_round_count"] == 2
    assert m["execution_process"]["tool_call_count"] == 1
    assert m["execution_process"]["validation_count"] == 1
    assert m["execution_process"]["end_to_end_duration_ms"] == 5000

    # 验证 4 项核心产物字段齐全（未配 S3 时回退本地相对路径）
    arts = done["artifacts"]
    for key in ("metrics_file", "ai_fix_patch", "golden_patch", "consistency_report"):
        assert arts[key] is not None


def test_batch_create_poll_and_external_script_shared_batch_id(
    api_app, service_container: ServiceContainer
) -> None:
    client = TestClient(api_app)

    # 方式 A：通过 POST /api/v1/batches 一次性触发整批
    batch_resp = client.post(
        "/api/v1/batches",
        json={
            "name": "nightly-full-eval",
            "model_name": "gemini-test",
            "repeat_count": 1,
            "metadata": {"skill_version": "placeholder-v0"},
        },
    )
    assert batch_resp.status_code == 202
    bdata = batch_resp.json()
    batch_id = bdata["batch_id"]
    assert bdata["total_samples"] == 3
    assert bdata["total_tasks"] == 3
    assert len(bdata["task_ids"]) == 3

    # 执行前两个任务，取消第三个任务
    service_container.worker.execute_task(bdata["task_ids"][0])
    service_container.worker.execute_task(bdata["task_ids"][1])
    cancel_resp = client.post(f"/api/v1/evaluations/{bdata['task_ids'][2]}/cancel")
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["status"] == "cancelled"

    detail = client.get(f"/api/v1/batches/{batch_id}").json()
    assert detail["sample_ids"] == bdata["sample_ids"]
    assert detail["summary"]["total_tasks"] == 3
    assert detail["summary"]["success"] == 2
    assert detail["summary"]["cancelled"] == 1
    assert detail["summary"]["completion_rate"] == 100.0
    assert detail["summary"]["avg_score"] == 92.5
    assert detail["summary"]["verdict_counts"] == {"CONSISTENT": 2}
    assert detail["summary"]["total_tokens"] == 5000

    # 方式 B：外部脚本并发单条 POST 携带同一 batch_id 自动归组
    script_batch_id = str(uuid.uuid4())
    for sid in ("demo/compile-error-001", "demo/ut-failure-002"):
        r = client.post(
            "/api/v1/evaluations",
            json={"task_id": sid, "batch_id": script_batch_id, "batch_name": "script-concurrent"},
        )
        assert r.status_code == 202
        assert r.json()["batch_id"] == script_batch_id

    script_batch = client.get(f"/api/v1/batches/{script_batch_id}").json()
    assert script_batch["name"] == "script-concurrent"
    assert script_batch["sample_ids"] == ["demo/compile-error-001", "demo/ut-failure-002"]
    assert script_batch["summary"]["total_tasks"] == 2


def test_troubleshooting_logs_files_retry_and_web_ui(
    api_app, service_container: ServiceContainer
) -> None:
    client = TestClient(api_app)

    # 1. 前端工作台与静态资源可正常访问
    ui_resp = client.get("/")
    assert ui_resp.status_code == 200
    assert "CI Self-Healing Eval" in ui_resp.text
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/styles.css").status_code == 200

    # 2. 运行一条任务并验证在线排障接口
    created = client.post(
        "/api/v1/evaluations",
        json={"task_id": "demo/compile-error-001", "model_name": "demo-m1"},
    ).json()
    task_id = created["id"]
    service_container.worker.execute_task(task_id)

    diag_resp = client.get(f"/api/v1/evaluations/{task_id}/diagnostic")
    assert diag_resp.status_code == 200
    diag = diag_resp.json()
    assert "step_0_reproduce_material" in diag["diagnostic"]
    file_keys = {f["key"] for f in diag["available_files"]}
    assert {"pipeline.log", "diagnostic.json", "ai_fix.patch", "metrics.yaml"}.issubset(file_keys)

    log_resp = client.get(f"/api/v1/evaluations/{task_id}/files/pipeline.log")
    assert log_resp.status_code == 200
    assert "Pipeline finished successfully" in log_resp.json()["content"]

    patch_resp = client.get(f"/api/v1/evaluations/{task_id}/files/ai_fix.patch")
    assert patch_resp.status_code == 200
    assert "+    return 'FIXED'" in patch_resp.json()["content"]

    # 3. 非白名单文件名一律返回 400（防路径穿越）
    bad_file = client.get(f"/api/v1/evaluations/{task_id}/files/etc_passwd")
    assert bad_file.status_code == 400

    # 4. 一键重试接口
    retry_resp = client.post(f"/api/v1/evaluations/{task_id}/retry")
    assert retry_resp.status_code == 202
    retry_id = retry_resp.json()["id"]
    assert retry_id != task_id
    retry_detail = client.get(f"/api/v1/evaluations/{retry_id}").json()
    assert retry_detail["run_index"] == 2
    assert retry_detail["model_name"] == "demo-m1"
