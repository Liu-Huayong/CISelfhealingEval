"""Step 4：指标采集 + 产物整理（纯本地无网络，亦可作为独立 CLI 运行）。

关键重构改进：
1. 优先读取结构化的 `patch_consistency.json`，仅在 JSON 缺失时回退解析 `patch_consistency.md`。
2. 严格按修复技能边界（`[SKILL_START] ci-self-healing` ~ `[SKILL_END] ci-self-healing`）解析日志。
3. 整理产物副本到 `analysis_report/`，输出 `result/metrics_<sample_id>_<run_id>.yaml`，
   并清理根目录临时文件（保留 `project/`、`golden.patch`、`reproduce.sh` 等核心目录）。
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from ci_eval.domain.models import TaskMetrics, parse_acceptance_result
from ci_eval.pipeline.context import PipelineContext, StepResult

_VALIDATION_KEYWORDS = (
    "test",
    "pytest",
    "mvn",
    "gradle",
    "compile",
    "build",
    "cargo",
    "go test",
    "npm run",
    "make",
    "reproduce.sh",
)
_ISO_TS_PATTERN = re.compile(
    r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))"
)
_VALID_API_SOURCES = {"agent_turn", "llm", "assistant", "main"}


def count_patch_lines(patch_text: str) -> tuple[int, int, int]:
    """解析 unified diff，返回 (added, deleted, changed=added+deleted)。"""
    added = 0
    deleted = 0
    for line in patch_text.splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            deleted += 1
    return added, deleted, added + deleted


def _extract_timestamp(line: str) -> datetime | None:
    match = _ISO_TS_PATTERN.search(line)
    if not match:
        return None
    try:
        return datetime.fromisoformat(match.group(1).replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_repair_debug_log(log_text: str) -> dict[str, int | None]:
    """只统计修复技能执行边界内的 Token 与执行过程指标。"""
    lines = log_text.splitlines()
    has_start_marker = any("[SKILL_START]" in line and "ci-self-healing" in line for line in lines)

    in_boundary = not has_start_marker
    first_ts: datetime | None = None
    last_ts: datetime | None = None

    input_tokens = 0
    output_tokens = 0
    cache_read_tokens = 0
    cache_write_tokens = 0
    rounds = 0
    tool_calls = 0
    validations = 0

    for line in lines:
        if "[SKILL_START]" in line and "ci-self-healing" in line:
            in_boundary = True
            ts = _extract_timestamp(line)
            if ts and first_ts is None:
                first_ts = ts
            continue

        if not in_boundary:
            continue

        ts = _extract_timestamp(line)
        if ts:
            if first_ts is None:
                first_ts = ts
            last_ts = ts

        if "[SKILL_END]" in line and "ci-self-healing" in line:
            in_boundary = False
            continue

        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            event = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue

        event_type = event.get("event")
        if event_type == "api_call":
            source = str(event.get("source", "agent_turn")).lower()
            if source not in _VALID_API_SOURCES:
                continue
            rounds += 1
            input_tokens += int(event.get("input_tokens") or 0)
            output_tokens += int(event.get("output_tokens") or 0)
            cache_read_tokens += int(event.get("cache_read_tokens") or 0)
            cache_write_tokens += int(event.get("cache_write_tokens") or 0)
        elif event_type == "tool_call":
            tool_calls += 1
            command = str(event.get("command") or event.get("args") or "").lower()
            if any(kw in command for kw in _VALIDATION_KEYWORDS):
                validations += 1

    total_tokens = input_tokens + output_tokens
    avg_input = (input_tokens // rounds) if rounds > 0 else None
    duration_ms = (
        int((last_ts - first_ts).total_seconds() * 1000)
        if first_ts is not None and last_ts is not None and last_ts >= first_ts
        else None
    )

    return {
        "total_tokens": total_tokens,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_write_tokens": cache_write_tokens,
        "avg_input_tokens_per_round": avg_input,
        "interaction_round_count": rounds,
        "tool_call_count": tool_calls,
        "validation_count": validations,
        "end_to_end_duration_ms": duration_ms,
    }


def parse_evaluation_report(
    eval_json_path: Path | None,
    eval_md_path: Path | None,
) -> dict[str, Any]:
    """优先解析 patch_consistency.json，缺失时回退解析 patch_consistency.md。"""
    if eval_json_path and eval_json_path.exists():
        try:
            payload = json.loads(eval_json_path.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                acceptance_result = payload.get("acceptance_result")
                verdict = payload.get("verdict")
                score = payload.get("score")
                if (verdict is None or score is None) and acceptance_result:
                    parsed_v, parsed_s = parse_acceptance_result(str(acceptance_result))
                    verdict = verdict or parsed_v
                    score = score if score is not None else parsed_s
                return {
                    "verdict": verdict,
                    "score": float(score) if score is not None else None,
                    "acceptance_result": acceptance_result,
                    "acceptance_item_results": payload.get("acceptance_item_results"),
                }
        except Exception:
            pass

    if eval_md_path and eval_md_path.exists():
        md_text = eval_md_path.read_text(encoding="utf-8", errors="ignore")
        match = re.search(
            r"(CONSISTENT|PARTIALLY_CONSISTENT|INCONSISTENT)\s*\(\s*(\d+(?:\.\d+)?)\s*/\s*100\s*\)",
            md_text,
            re.IGNORECASE,
        )
        if match:
            acceptance_result = f"{match.group(1).upper()} ({match.group(2)}/100)"
            verdict, score = parse_acceptance_result(acceptance_result)
            return {
                "verdict": verdict,
                "score": score,
                "acceptance_result": acceptance_result,
                "acceptance_item_results": None,
            }

    return {
        "verdict": None,
        "score": None,
        "acceptance_result": None,
        "acceptance_item_results": None,
    }


def collect_metrics(
    *,
    task_id: str,
    debug_log_path: Path,
    ai_fix_patch_path: Path,
    eval_json_path: Path | None = None,
    eval_md_path: Path | None = None,
    reproduce_failed_before_fix: bool | None = None,
    build_passed_after_fix: bool | None = None,
) -> TaskMetrics:
    """纯函数指标采集器，便于单元测试与 CLI 独立排查。"""
    log_stats = parse_repair_debug_log(debug_log_path.read_text(encoding="utf-8", errors="ignore"))
    added, deleted, changed = count_patch_lines(
        ai_fix_patch_path.read_text(encoding="utf-8", errors="ignore")
    )
    eval_stats = parse_evaluation_report(eval_json_path, eval_md_path)

    return TaskMetrics(
        task_id=task_id,
        verdict=eval_stats["verdict"],
        score=eval_stats["score"],
        acceptance_result=eval_stats["acceptance_result"],
        acceptance_item_results=eval_stats["acceptance_item_results"],
        patch_added_lines=added,
        patch_deleted_lines=deleted,
        patch_changed_lines=changed,
        total_tokens=log_stats["total_tokens"],
        input_tokens=log_stats["input_tokens"],
        output_tokens=log_stats["output_tokens"],
        cache_read_tokens=log_stats["cache_read_tokens"],
        cache_write_tokens=log_stats["cache_write_tokens"],
        avg_input_tokens_per_round=log_stats["avg_input_tokens_per_round"],
        interaction_round_count=log_stats["interaction_round_count"],
        tool_call_count=log_stats["tool_call_count"],
        validation_count=log_stats["validation_count"],
        end_to_end_duration_ms=log_stats["end_to_end_duration_ms"],
        reproduce_failed_before_fix=reproduce_failed_before_fix,
        build_passed_after_fix=build_passed_after_fix,
    )


def run_step4_collect_metrics(ctx: PipelineContext) -> StepResult:
    if not ctx.debug_log_path.exists():
        return StepResult.fail("Missing debug.log required for metrics collection")
    if not ctx.ai_fix_patch_path.exists():
        return StepResult.fail("Missing ai_fix.patch required for metrics collection")

    metrics = collect_metrics(
        task_id=ctx.task.id,
        debug_log_path=ctx.debug_log_path,
        ai_fix_patch_path=ctx.ai_fix_patch_path,
        eval_json_path=ctx.eval_json_path,
        eval_md_path=ctx.eval_md_path,
        reproduce_failed_before_fix=ctx.reproduce_failed_before_fix,
        build_passed_after_fix=ctx.build_passed_after_fix,
    )

    # 1. 输出 YAML 指标文件
    ctx.result_dir.mkdir(parents=True, exist_ok=True)
    metrics_filename = f"metrics_{ctx.sample.safe_id}_{ctx.task.id}.yaml"
    metrics_yaml_path = ctx.result_dir / metrics_filename
    metrics_yaml_path.write_text(
        yaml.safe_dump(metrics.to_yaml_dict(), allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    # 2. 整理报告与日志到 analysis_report/（golden.patch 与 diagnostic.json 留根目录）
    ctx.analysis_report_dir.mkdir(parents=True, exist_ok=True)
    files_to_archive = (
        ctx.ai_fix_patch_path,
        ctx.debug_log_path,
        ctx.error_log_path,
        ctx.eval_debug_log_path,
        ctx.analysis_fix_md_path,
        ctx.eval_md_path,
        ctx.eval_json_path,
    )
    for src in files_to_archive:
        if src.exists() and src.is_file():
            shutil.copy2(src, ctx.analysis_report_dir / src.name)

    # 3. 清理根目录临时文件（保留 project/、golden.patch、reproduce.sh、result/、analysis_report/）
    temp_root_files = (
        ctx.ai_fix_patch_path,
        ctx.debug_log_path,
        ctx.error_log_path,
        ctx.eval_debug_log_path,
        ctx.analysis_fix_md_path,
        ctx.eval_md_path,
        ctx.eval_json_path,
        ctx.fail_commit_path,
        ctx.task_json_path,
    )
    for tmp in temp_root_files:
        if tmp.exists() and tmp.is_file():
            tmp.unlink()

    ctx.metrics = metrics
    ctx.metrics_yaml_path = metrics_yaml_path
    return StepResult.success(
        metrics_file=str(metrics_yaml_path),
        verdict=metrics.verdict,
        score=metrics.score,
    )


def main(argv: list[str] | None = None) -> int:
    """独立 CLI 入口：便于离线排查和单元测试验证。"""
    parser = argparse.ArgumentParser(description="Collect evaluation metrics to YAML.")
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--debug-log", type=Path, required=True)
    parser.add_argument("--ai-patch", type=Path, required=True)
    parser.add_argument("--eval-json", type=Path, default=None)
    parser.add_argument("--eval-md", type=Path, default=None)
    parser.add_argument("-o", "--output", type=Path, required=True)
    args = parser.parse_args(argv)

    metrics = collect_metrics(
        task_id=args.task_id,
        debug_log_path=args.debug_log,
        ai_fix_patch_path=args.ai_patch,
        eval_json_path=args.eval_json,
        eval_md_path=args.eval_md,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        yaml.safe_dump(metrics.to_yaml_dict(), allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
