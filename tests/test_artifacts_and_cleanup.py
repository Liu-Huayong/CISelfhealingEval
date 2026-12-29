"""产物存储（MinIO 自动建桶 + 动态预签名 URL + 跨节点回读 + 本地回退）与过期任务回收测试。"""

from __future__ import annotations

import io
import uuid
from datetime import timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from ci_eval.config import AppConfig
from ci_eval.domain.models import EvalTask, TaskStatus, utc_now
from ci_eval.service.app import ServiceContainer
from ci_eval.storage.artifacts import ArtifactStorage


class _FakeS3Client:
    def __init__(
        self,
        fail_upload: bool = False,
        bucket_exists: bool = True,
        endpoint_label: str = "http://minio:9000",
    ) -> None:
        self.fail_upload = fail_upload
        self.bucket_exists = bucket_exists
        self.endpoint_label = endpoint_label
        self.created_buckets: list[str] = []
        self.uploaded: dict[tuple[str, str], bytes] = {}

    def head_bucket(self, Bucket: str) -> None:
        if not self.bucket_exists:
            raise KeyError(f"NoSuchBucket: {Bucket}")

    def create_bucket(self, Bucket: str) -> None:
        self.bucket_exists = True
        self.created_buckets.append(Bucket)

    def upload_file(self, filename: str, bucket: str, key: str) -> None:
        if self.fail_upload:
            raise ConnectionError("MinIO unreachable")
        self.uploaded[(bucket, key)] = Path(filename).read_bytes()

    def get_object(self, Bucket: str, Key: str) -> dict:
        return {"Body": io.BytesIO(self.uploaded[(Bucket, Key)])}

    def generate_presigned_url(self, op: str, Params: dict, ExpiresIn: int) -> str:
        return f"{self.endpoint_label}/{Params['Bucket']}/{Params['Key']}?sig=fresh&exp={ExpiresIn}"


def test_artifact_storage_minio_autocreate_public_presign_and_fallback(
    mock_config: AppConfig, tmp_path: Path
) -> None:
    mock_config.s3.enabled = True
    mock_config.s3.endpoint_url = "http://minio:9000"
    mock_config.s3.public_endpoint_url = "http://localhost:9000"
    mock_config.s3.bucket = "eval-bucket"
    mock_config.s3.access_key = "minioadmin"
    mock_config.s3.secret_key = "minioadmin123"

    sample_file = mock_config.evaluations_dir_path / "task_demo" / "t1" / "ai_fix.patch"
    sample_file.parent.mkdir(parents=True, exist_ok=True)
    sample_file.write_text("+ok\n", encoding="utf-8")

    # 1. MinIO 正常且 bucket 不存在时自动建桶；上传走内部地址，预签名走对外 public 地址
    fake_internal = _FakeS3Client(bucket_exists=False, endpoint_label="http://minio:9000")
    fake_public = _FakeS3Client(bucket_exists=True, endpoint_label="http://localhost:9000")
    storage = ArtifactStorage(mock_config, s3_client=fake_internal, presign_client=fake_public)

    ref = storage.upload_file("t1", sample_file)
    assert fake_internal.created_buckets == ["eval-bucket"]
    assert ref == "s3://eval-bucket/tasks/t1/ai_fix.patch"
    assert storage.ping() is True

    resolved = storage.resolve_artifact_urls({"ai_fix_patch": ref})
    assert resolved is not None
    assert resolved["ai_fix_patch"].startswith(
        "http://localhost:9000/eval-bucket/tasks/t1/ai_fix.patch?"
    )

    read_back = storage.read_text(ref)
    assert read_back is not None
    assert read_back[0] == "+ok\n"

    # 2. MinIO 故障时：静默回退为相对 data/evaluations 的本地路径
    broken_storage = ArtifactStorage(mock_config, s3_client=_FakeS3Client(fail_upload=True))
    fallback = broken_storage.upload_file("t1", sample_file, failed=True)
    assert fallback == "task_demo/t1/ai_fix.patch"


def test_file_viewer_falls_back_to_minio_when_local_missing(
    api_app, service_container: ServiceContainer
) -> None:
    fake_minio = _FakeS3Client()
    fake_minio.uploaded[("eval-bucket", "tasks/t-minio/pipeline.log")] = (
        b"2026-12-29T12:00:00Z [INFO] loaded from minio\n"
    )
    service_container.config.s3.enabled = True
    service_container.config.s3.endpoint_url = "http://localhost:9000"
    service_container.config.s3.bucket = "eval-bucket"
    service_container.config.s3.access_key = "minioadmin"
    service_container.config.s3.secret_key = "minioadmin123"
    service_container.artifacts = ArtifactStorage(service_container.config, s3_client=fake_minio)

    task_id = str(uuid.uuid4())
    task = EvalTask(
        id=task_id,
        dataset_sample_id="demo/compile-error-001",
        status=TaskStatus.SUCCESS,
        artifacts={"pipeline_log": "s3://eval-bucket/tasks/t-minio/pipeline.log"},
    )
    service_container.repo.create_task(task)

    client = TestClient(api_app)
    resp = client.get(f"/api/v1/evaluations/{task_id}/files/pipeline.log")
    assert resp.status_code == 200
    body = resp.json()
    assert body["exists"] is True
    assert "loaded from minio" in body["content"]


def test_worker_reclaims_stale_running_task_and_removes_container(
    service_container: ServiceContainer,
) -> None:
    task = EvalTask(id=str(uuid.uuid4()), dataset_sample_id="demo/compile-error-001")
    service_container.repo.create_task(task)
    service_container.repo.mark_running(task.id, "step_2_reproduce_heal")

    service_container.runtime.start_container(task.container_name, "mock/img")
    old_ts = (utc_now() - timedelta(seconds=600)).isoformat()
    service_container.repo._conn.execute(  # type: ignore[attr-defined]
        "UPDATE task SET heartbeat_at = ? WHERE id = ?", (old_ts, task.id)
    )
    service_container.repo._conn.commit()  # type: ignore[attr-defined]

    summary = service_container.worker.reclaim_stale_tasks()
    assert summary["reclaimed_running"] == 1
    assert service_container.runtime.list_eval_containers() == []

    updated = service_container.repo.get_task(task.id)
    assert updated is not None
    assert updated.status == TaskStatus.FAILED
    assert updated.error_type == "WorkerTimeout"
    assert updated.failed_step == "step_2_reproduce_heal"
