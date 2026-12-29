"""统一日志配置与单任务持久化日志工具。

解决问题：
1. 服务启动时自动配置统一格式的结构化日志（UTC 时间 + 模块 + 级别）。
2. 每个评测任务在工作目录下落盘独立的 `pipeline.log`，记录每阶段起止、命令退出码、
   容器生命周期、异常堆栈摘要与产物路径，方便在前端或终端一站式排障。
"""

from __future__ import annotations

import logging
import sys
from datetime import UTC, datetime
from pathlib import Path


def configure_logging(level: int = logging.INFO) -> None:
    """幂等初始化根日志器，确保 uvicorn / worker / 脚本输出一致。"""
    root = logging.getLogger()
    if getattr(root, "_ci_eval_configured", False):
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)sZ [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
    )
    root.handlers = [handler]
    root.setLevel(level)
    root._ci_eval_configured = True  # type: ignore[attr-defined]


class TaskLogger:
    """面向单个评测任务的持久化日志记录器，同步写入 `pipeline.log` 与标准日志。"""

    def __init__(self, task_id: str, log_path: Path) -> None:
        self._task_id = task_id
        self._log_path = log_path
        self._std_logger = logging.getLogger("ci_eval.pipeline")
        self._log_path.parent.mkdir(parents=True, exist_ok=True)

    def _write(self, level: str, step: str | None, message: str) -> None:
        ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        step_tag = f"[{step}] " if step else ""
        line = f"{ts} [{level}] [task={self._task_id[:8]}] {step_tag}{message}"
        with self._log_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

        log_level = getattr(logging, level, logging.INFO)
        self._std_logger.log(log_level, "[task=%s] %s%s", self._task_id[:8], step_tag, message)

    def info(self, message: str, *, step: str | None = None) -> None:
        self._write("INFO", step, message)

    def warning(self, message: str, *, step: str | None = None) -> None:
        self._write("WARNING", step, message)

    def error(self, message: str, *, step: str | None = None) -> None:
        self._write("ERROR", step, message)
