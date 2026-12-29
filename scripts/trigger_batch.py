#!/usr/bin/env python3
"""批次评测触发与进度轮询脚本。

示例：
  # 触发全量样本批次并等待完成
  python scripts/trigger_batch.py --name "2026-12-29-exp1" --model "my-model-v1" --wait

  # 仅触发指定分类的样本，每个样本跑 2 次
  python scripts/trigger_batch.py --name "compile-err-pass2" --category "源码编译错误" --repeat 2
"""

from __future__ import annotations

import argparse
import json
import sys
import time

import httpx


def main() -> int:
    parser = argparse.ArgumentParser(description="Trigger and monitor a CI evaluation batch.")
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--name", required=True, help="Human-readable batch name")
    parser.add_argument("--description", default=None)
    parser.add_argument("--model", dest="model_name", default=None)
    parser.add_argument("--skill-version", default=None)
    parser.add_argument("--category", default=None)
    parser.add_argument("--language", dest="task_language", default=None)
    parser.add_argument("--samples", nargs="*", default=None, help="Explicit sample IDs")
    parser.add_argument("--repeat", type=int, default=1, help="Runs per sample")
    parser.add_argument("--wait", action="store_true", help="Poll until batch finishes")
    parser.add_argument("--poll-interval", type=int, default=10)
    args = parser.parse_args()

    metadata = {}
    if args.skill_version:
        metadata["skill_version"] = args.skill_version

    payload = {
        "name": args.name,
        "description": args.description,
        "trigger_source": "script:trigger_batch.py",
        "sample_ids": args.samples,
        "category": args.category,
        "task_language": args.task_language,
        "repeat_count": args.repeat,
        "model_name": args.model_name,
        "metadata": metadata,
    }

    with httpx.Client(base_url=args.base_url.rstrip("/"), timeout=30.0) as client:
        resp = client.post("/api/v1/batches", json=payload)
        if resp.status_code != 202:
            print(f"Failed to create batch ({resp.status_code}): {resp.text}", file=sys.stderr)
            return 1

        batch_info = resp.json()
        batch_id = batch_info["batch_id"]
        print(
            f"Batch created: id={batch_id} name={batch_info['name']} "
            f"samples={batch_info['total_samples']} tasks={batch_info['total_tasks']}"
        )
        print(f"Poll URL: {args.base_url.rstrip('/')}{batch_info['poll_url']}")

        if not args.wait:
            return 0

        while True:
            detail_resp = client.get(batch_info["poll_url"])
            detail_resp.raise_for_status()
            detail = detail_resp.json()
            s = detail["summary"]
            print(
                f"[batch={batch_id[:8]}] {s['completion_rate']:5.1f}% | "
                f"queued={s['queued']} running={s['running']} "
                f"success={s['success']} failed={s['failed']} cancelled={s['cancelled']} | "
                f"avg_score={s['avg_score']}"
            )
            if s["queued"] == 0 and s["running"] == 0:
                print("\nFinal Batch Summary:")
                print(json.dumps(s, ensure_ascii=False, indent=2))
                return 0 if s["failed"] == 0 else 2
            time.sleep(max(1, args.poll_interval))


if __name__ == "__main__":
    raise SystemExit(main())
