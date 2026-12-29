"""Step 4 指标采集器纯逻辑与独立 CLI 测试。"""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from ci_eval.pipeline.step4_collect_metrics import (
    collect_metrics,
    count_patch_lines,
    parse_repair_debug_log,
)
from ci_eval.pipeline.step4_collect_metrics import main as metrics_cli_main


def test_parse_repair_debug_log_respects_skill_boundaries_and_source_filter() -> None:
    log_text = "\n".join(
        [
            # 边界外的调用不应计入
            json.dumps(
                {
                    "event": "api_call",
                    "source": "agent_turn",
                    "input_tokens": 99999,
                    "output_tokens": 999,
                }
            ),
            "2026-12-29T12:00:00Z [SKILL_START] ci-self-healing",
            # 非法来源不应计入
            json.dumps(
                {
                    "event": "api_call",
                    "source": "health_probe",
                    "input_tokens": 500,
                    "output_tokens": 50,
                }
            ),
            json.dumps(
                {
                    "event": "api_call",
                    "source": "agent_turn",
                    "input_tokens": 1000,
                    "output_tokens": 200,
                    "cache_read_tokens": 300,
                    "cache_write_tokens": 50,
                }
            ),
            json.dumps({"event": "tool_call", "tool": "read_file", "command": "cat foo.py"}),
            json.dumps({"event": "tool_call", "tool": "bash", "command": "mvn -B test"}),
            "2026-12-29T12:00:12.500Z [SKILL_END] ci-self-healing",
            json.dumps(
                {
                    "event": "api_call",
                    "source": "agent_turn",
                    "input_tokens": 88888,
                    "output_tokens": 888,
                }
            ),
        ]
    )

    stats = parse_repair_debug_log(log_text)
    assert stats["input_tokens"] == 1000
    assert stats["output_tokens"] == 200
    assert stats["total_tokens"] == 1200
    assert stats["cache_read_tokens"] == 300
    assert stats["cache_write_tokens"] == 50
    assert stats["avg_input_tokens_per_round"] == 1000
    assert stats["interaction_round_count"] == 1
    assert stats["tool_call_count"] == 2
    assert stats["validation_count"] == 1
    assert stats["end_to_end_duration_ms"] == 12500


def test_count_patch_lines_ignores_diff_headers() -> None:
    diff = (
        "diff --git a/a.py b/a.py\n"
        "--- a/a.py\n"
        "+++ b/a.py\n"
        "@@ -1,2 +1,3 @@\n"
        "-old_line\n"
        "+new_line_1\n"
        "+new_line_2\n"
    )
    assert count_patch_lines(diff) == (2, 1, 3)


def test_collect_metrics_prefers_json_and_falls_back_to_markdown(tmp_path: Path) -> None:
    debug_log = tmp_path / "debug.log"
    debug_log.write_text("", encoding="utf-8")
    patch = tmp_path / "ai_fix.patch"
    patch.write_text("+x\n-y\n", encoding="utf-8")
    md = tmp_path / "patch_consistency.md"
    md.write_text("Result: PARTIALLY_CONSISTENT (76.47/100)\n", encoding="utf-8")

    # 1. 仅存在 Markdown 时可回退解析
    m_md = collect_metrics(
        task_id="t1",
        debug_log_path=debug_log,
        ai_fix_patch_path=patch,
        eval_md_path=md,
    )
    assert m_md.verdict == "PARTIALLY_CONSISTENT"
    assert m_md.score == 76.47

    # 2. JSON 存在时优先解析 JSON 且能通过独立 CLI 输出合法 YAML
    js = tmp_path / "patch_consistency.json"
    js.write_text(
        json.dumps(
            {
                "verdict": "CONSISTENT",
                "score": 98.0,
                "acceptance_result": "CONSISTENT (98.0/100)",
                "acceptance_item_results": [
                    {"step": "1", "dimension": "编译", "score": "100%", "status": "PASS"}
                ],
            }
        ),
        encoding="utf-8",
    )
    out_yaml = tmp_path / "metrics.yaml"
    exit_code = metrics_cli_main(
        [
            "--task-id",
            "t1",
            "--debug-log",
            str(debug_log),
            "--ai-patch",
            str(patch),
            "--eval-json",
            str(js),
            "--eval-md",
            str(md),
            "-o",
            str(out_yaml),
        ]
    )
    assert exit_code == 0
    loaded = yaml.safe_load(out_yaml.read_text(encoding="utf-8"))
    assert loaded["repair_result"]["verdict"] == "CONSISTENT"
    assert loaded["repair_result"]["score"] == 98.0
    assert loaded["repair_result"]["patch_changed_lines"] == 2
