---
name: ci-self-healing
status: placeholder
description: Placeholder for the CI self-healing repair agent skill. Replace with the real skill before running production evaluations.
---

# ci-self-healing（占位骨架）

> **当前状态**：占位文件（框架已就绪，待补充真实修复技能与辅助脚本）。
> 替换真实技能后，请删除 frontmatter 中的 `status: placeholder`（或改为 `status: ready`）。

## 框架调用约定

Step 1 会将本目录整体拷贝至容器 `/home/codeagent/.cac/skills/ci-self-healing/`。
Step 2 以 `codeagent` 用户在 `/workspace` 下非交互执行：

```bash
codeagent --print --skip-safe-check \
  --debug-file /workspace/fix_output/debug.log \
  --dangerously-skip-permissions \
  "/ci-self-healing /workspace/project /workspace/fix_output"
```

## 期望产出

- 修复后的代码改动位于 `/workspace/project`（框架将对 `fail_commit` 生成 `ai_fix.patch`）
- `/workspace/fix_output/debug.log`：修复交互日志（Step 4 指标采集来源）
- `/workspace/fix_output/analysis-fix.md`：根因分析与修复说明
