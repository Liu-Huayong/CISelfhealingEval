---
name: patch-consistency-eval
status: placeholder
description: Placeholder for the patch consistency evaluation skill. Replace with the real skill before running production evaluations.
---

# patch-consistency-eval（占位骨架）

> **当前状态**：占位文件（框架已就绪，待补充真实评估技能与打分脚本）。
> 替换真实技能后，请删除 frontmatter 中的 `status: placeholder`（或改为 `status: ready`）。

## 框架调用约定

**严禁在 Step 1 提前注入本目录**。框架仅在 Step 3 调用前将本目录拷贝至容器
`/home/codeagent/.cac/skills/patch-consistency-eval/`，随后执行：

```bash
codeagent --print --skip-safe-check \
  --debug-file /workspace/eval_output/eval_debug.log \
  --dangerously-skip-permissions \
  "/patch-consistency-eval /workspace/fix_output/ai_fix.patch /workspace/golden.patch \
   --build-log /workspace/error.log --source-root /workspace/project \
   --reproduce-sh /workspace/reproduce.sh --fail-commit <sha> \
   -o /workspace/eval_output/patch_consistency.md --json"
```

## 期望产出

- `/workspace/eval_output/patch_consistency.md`：人工可读一致性评估报告
- `/workspace/eval_output/patch_consistency.json`：结构化评估结果（Step 4 优先解析此文件）
  ```json
  {
    "verdict": "PARTIALLY_CONSISTENT",
    "score": 76.47,
    "acceptance_result": "PARTIALLY_CONSISTENT (76.47/100)",
    "acceptance_item_results": [
      {"step": "1", "dimension": "门禁复现", "score": "100.0%", "status": "PASS"}
    ]
  }
  ```
- `/workspace/eval_output/eval_debug.log`：评估阶段调试日志
