#!/usr/bin/env python3
"""孤儿评测容器兜底清理脚本（可配合 cron 每 30 分钟运行一次）。

检查宿主机所有 `ci-eval-*` 容器：若数据库中对应任务不存在或已非 `running`
（且未设置 keep_container），则强制删除，防止异常崩溃导致容器泄漏。
"""

from __future__ import annotations

import argparse

from ci_eval.config import load_config
from ci_eval.domain.models import TaskStatus
from ci_eval.runtime.container import create_container_runtime
from ci_eval.storage.repository import create_repository


def cleanup_orphan_containers(dry_run: bool = False) -> list[str]:
    cfg = load_config()
    repo = create_repository(cfg)
    runtime = create_container_runtime(cfg)

    removed: list[str] = []
    for name in runtime.list_eval_containers(prefix="ci-eval-"):
        raw_id = name.removeprefix("ci-eval-").removesuffix("-eval")
        task = repo.get_task(raw_id)
        is_eval_sidecar = name.endswith("-eval")

        should_remove = task is None or (
            task.status != TaskStatus.RUNNING and (is_eval_sidecar or not task.keep_container)
        )
        if should_remove:
            removed.append(name)
            if not dry_run:
                runtime.remove_container(name)
    return removed


def main() -> int:
    parser = argparse.ArgumentParser(description="Clean up orphaned ci-eval-* containers.")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    removed = cleanup_orphan_containers(dry_run=args.dry_run)
    action = "Would remove" if args.dry_run else "Removed"
    print(f"{action} {len(removed)} container(s): {removed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
