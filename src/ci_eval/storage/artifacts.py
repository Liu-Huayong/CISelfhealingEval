"""产物存储模块：MinIO / S3 懒加载上传 + 本地回退 + 查询时动态签发预签名 URL。

MinIO 专项适配：
1. 强制使用 `addressing_style="path"` 与 `signature_version="s3v4"`，兼容本地及容器 MinIO。
2. 首次连接时按需自动检查并创建 Bucket（`ensure_bucket=True`）。
3. 区分内部上传地址（如 `http://minio:9000`）与对外签发地址（`public_endpoint_url`，如 `http://localhost:9000`），
   确保 Docker Compose 内上传正常且浏览器能直接下载预签名链接。
4. 支持 `read_text()`：当 API 与 Worker 不共享本地磁盘时，前端排障器可直接从 MinIO 回读日志和补丁。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from ci_eval.config import AppConfig

logger = logging.getLogger(__name__)


def _parse_s3_ref(ref: str) -> tuple[str, str] | None:
    if not ref.startswith("s3://"):
        return None
    without_scheme = ref[len("s3://") :]
    if "/" not in without_scheme:
        return None
    bucket, key = without_scheme.split("/", 1)
    if not bucket or not key:
        return None
    return bucket, key


class ArtifactStorage:
    def __init__(
        self,
        config: AppConfig,
        s3_client: Any = None,
        presign_client: Any = None,
    ) -> None:
        self._config = config
        self._s3_cfg = config.s3
        self._client: Any = s3_client
        self._presign_client: Any = presign_client
        self._bucket_verified = False

    def _build_boto_client(self, endpoint_url: str) -> Any:
        import boto3
        from botocore.config import Config

        return boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            aws_access_key_id=self._s3_cfg.access_key,
            aws_secret_access_key=self._s3_cfg.secret_key,
            region_name=self._s3_cfg.region,
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                connect_timeout=5,
                read_timeout=30,
            ),
        )

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        if not self._s3_cfg.is_configured:
            return None
        try:
            self._client = self._build_boto_client(self._s3_cfg.endpoint_url)
            return self._client
        except Exception as exc:
            logger.warning("MinIO/S3 client init failed; falling back to local paths: %s", exc)
            return None

    def _get_presign_client(self) -> Any:
        if self._presign_client is not None:
            return self._presign_client
        if not self._s3_cfg.is_configured:
            return self._client
        if (
            self._s3_cfg.effective_public_endpoint_url == self._s3_cfg.endpoint_url
            and self._client is not None
        ):
            return self._client
        try:
            self._presign_client = self._build_boto_client(
                self._s3_cfg.effective_public_endpoint_url
            )
            return self._presign_client
        except Exception:
            return self._get_client()

    def ensure_bucket(self) -> bool:
        """确保目标 Bucket 存在（MinIO 首次启动时自动创建）。"""
        client = self._get_client()
        if client is None:
            return False
        if self._bucket_verified:
            return True
        try:
            client.head_bucket(Bucket=self._s3_cfg.bucket)
            self._bucket_verified = True
            return True
        except Exception:
            if not self._s3_cfg.ensure_bucket:
                return False
            try:
                client.create_bucket(Bucket=self._s3_cfg.bucket)
                self._bucket_verified = True
                logger.info("Created MinIO/S3 bucket: %s", self._s3_cfg.bucket)
                return True
            except Exception as exc:
                logger.warning(
                    "Unable to ensure MinIO/S3 bucket=%s (%s)",
                    self._s3_cfg.bucket,
                    type(exc).__name__,
                )
                return False

    def ping(self) -> bool:
        """健康检查：未启用 S3 时返回 True；启用时校验 MinIO/S3 连通性与 Bucket。"""
        if not self._s3_cfg.enabled:
            return True
        if not self._s3_cfg.is_configured:
            return False
        return self.ensure_bucket()

    def _relative_local_path(self, local_path: Path) -> str:
        eval_root = self._config.evaluations_dir_path
        try:
            return str(local_path.resolve().relative_to(eval_root))
        except ValueError:
            return str(local_path)

    def upload_file(
        self,
        task_id: str,
        local_path: Path,
        filename: str | None = None,
        failed: bool = False,
    ) -> str | None:
        """上传单个产物文件；不存在返回 None，MinIO/S3 不可用回退本地相对路径。"""
        if not local_path.exists() or not local_path.is_file():
            return None

        target_name = filename or local_path.name
        prefix = f"tasks/{task_id}/failed" if failed else f"tasks/{task_id}"
        object_key = f"{prefix}/{target_name}"

        client = self._get_client()
        if client is not None and self.ensure_bucket():
            try:
                client.upload_file(str(local_path), self._s3_cfg.bucket, object_key)
                logger.info("Uploaded artifact key=%s", object_key)
                return f"s3://{self._s3_cfg.bucket}/{object_key}"
            except Exception as exc:
                logger.warning(
                    "Artifact upload failed for key=%s (%s); falling back to local path",
                    object_key,
                    type(exc).__name__,
                )

        return self._relative_local_path(local_path)

    def upload_task_artifacts(
        self,
        task_id: str,
        file_map: dict[str, Path | None],
        failed: bool = False,
    ) -> dict[str, str]:
        """批量上传任务产物，仅返回实际存在的非空键。"""
        stored: dict[str, str] = {}
        for field_name, path in file_map.items():
            if path is None:
                continue
            ref = self.upload_file(task_id=task_id, local_path=path, failed=failed)
            if ref:
                stored[field_name] = ref
        return stored

    def presign_ref(self, ref: str) -> str:
        """将 `s3://bucket/key` 动态签发为预签名 URL；非 S3 引用原样返回。"""
        parsed = _parse_s3_ref(ref)
        if parsed is None:
            return ref
        bucket, object_key = parsed
        client = self._get_presign_client()
        if client is None:
            return ref
        try:
            return str(
                client.generate_presigned_url(
                    "get_object",
                    Params={"Bucket": bucket, "Key": object_key},
                    ExpiresIn=self._s3_cfg.presign_expires_seconds,
                )
            )
        except Exception as exc:
            logger.warning(
                "Failed to presign key=%s (%s); returning raw ref",
                object_key,
                type(exc).__name__,
            )
            return ref

    def read_text(self, ref: str, max_bytes: int = 512 * 1024) -> tuple[str, int, bool] | None:
        """从 MinIO/S3 读取文本产物内容（用于跨节点排障回退）。"""
        parsed = _parse_s3_ref(ref)
        if parsed is None:
            return None
        bucket, object_key = parsed
        client = self._get_client()
        if client is None:
            return None
        try:
            obj = client.get_object(Bucket=bucket, Key=object_key)
            body = obj["Body"].read()
            truncated = len(body) > max_bytes
            text = body[-max_bytes:].decode("utf-8", errors="replace")
            return text, len(body), truncated
        except Exception as exc:
            logger.warning(
                "Failed to read object key=%s from MinIO/S3 (%s)",
                object_key,
                type(exc).__name__,
            )
            return None

    def resolve_artifact_urls(self, artifacts: dict[str, Any] | None) -> dict[str, Any] | None:
        """查询任务详情时将产物引用解析为可访问 URL（不打印完整签名 URL）。"""
        if not artifacts:
            return None
        resolved: dict[str, Any] = {}
        for key, value in artifacts.items():
            if isinstance(value, str):
                resolved[key] = self.presign_ref(value)
            elif value is not None:
                resolved[key] = value
        return resolved or None
