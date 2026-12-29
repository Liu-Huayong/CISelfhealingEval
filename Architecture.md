# CI 自愈评测系统 — 架构设计与实现规格书（v4.0）

> 版本: v4.0（2026-12-29，面向可读性、批次评测与工程可靠性重构）
> 定位: 系统架构权威规格与契约说明；100% 向后兼容 v3.0 HTTP/指标契约，同时修复 v3.0 中的超时冲突、URL 过期、容器污染与批次缺失等问题。
> 说明: 文档不含任何公司内部环境、平台、主机、凭据信息；真实值仅来自配置文件或环境变量。

## 1. 系统总览与分层架构

```
客户端 / 触发脚本 (scripts/trigger_batch.py)
       │ HTTP (单任务 / 批次触发 / 轮询 / 取消)
       ▼
[service/]  FastAPI API 服务（无 docker.sock 权限；启动幂等导入 tasks.jsonl）
       │ 事务落库 (eval_batch / task) → 投递异步队列（投递失败即标 failed，不留僵尸）
       ▼
[runtime/]  异步队列（生产 Celery+Redis / 本机 LocalThreadQueue）
       ▼
[service/]  EvaluationWorker ──► [pipeline/] 5 阶段纯流水线（零 DB/API 依赖）
                                   ├── Step 0: 获取复现材料（支持离线快照缓存）
                                   ├── Step 1: 准备修复容器（仅注入 ci-self-healing）
                                   ├── Step 2: 复现失败 + AI 修复（基于 fail_commit 生成补丁）
                                   ├── Step 3: 干净容器确定性门禁 + 延迟注入评估技能打分
                                   └── Step 4: 指标采集（JSON 优先）+ 产物整理
                                         │
                                         ▼
[storage/]  PostgreSQL 16 (4 张表) / SQLite + 对象存储（存稳定 object_key，查询时动态签发 URL）
                                         ▲
[service/]  Beat 定时清理（基于 heartbeat_at 租约回收失活任务，避免误杀长任务）
```

### 1.1 代码目录（按人脑心智模型 5 层划分）

| 目录 | 定位 | 严格边界 |
|------|------|----------|
| `src/ci_eval/config.py` | 统一配置与不变量校验 | 路径基于工程根；密码 URL 编码；不打印凭据 |
| `src/ci_eval/domain/` | 领域模型、状态机与 HTTP Schema | 零 DB / 零容器 / 零网络依赖 |
| `src/ci_eval/storage/` | 数据库仓储与产物存储 | 唯一允许读写数据库与 S3 的层 |
| `src/ci_eval/runtime/` | 容器运行时与任务队列适配 | 封装 Docker/Mock 与 Celery/Local 差异及资产预检 |
| `src/ci_eval/pipeline/` | Step 0–4 评测流水线与指标采集 | **严禁读写 DB 或调 API**，仅通过 `PipelineObserver` 回调 |
| `src/ci_eval/service/` | FastAPI 路由、Worker、Celery/Beat | 编排业务与外部调度 |

---

## 2. 数据模型（4 张表，升级支持批次评测）

详见幂等建表脚本 `sql/init.sql`：

| 表名 | 主键 | 作用与关系 |
|------|------|------------|
| `dataset_sample` | `id` (TEXT) | 评测项静态定义（来源于 `tasks.jsonl`），1 : N `task` |
| `eval_batch` | `id` (UUID) | **新增**：批次定义，显式快照 `sample_ids`（JSONB）、`total_tasks`、`metadata`（模型/Skill 版本等），1 : N `task` |
| `task` | `id` (UUID) | 单次任务执行记录，含 `batch_id`（可空）、`run_index`、`heartbeat_at`、`model_name`、`timed_out`、`artifacts`（存 `s3://bucket/key` 或本地相对路径），1 : 0..1 `metrics` |
| `metrics` | `task_id` (UUID) | 17 项核心指标 + 2 项确定性门禁扩展列（`reproduce_failed_before_fix`、`build_passed_after_fix`） |

### 2.1 状态机与心跳租约（修复 v3.0 1h vs 110m 冲突）

```
POST ──► queued ──Worker 领取──► running ──Step 0→4 全通──► success
           │                        ├── 任一步失败 ────────► failed
           │                        ├── 人工取消 ──────────► cancelled
           │                        └── 心跳失活 (>300s) 或超硬上限 (>6600s) ──► failed (WorkerTimeout)
           ├── 人工取消 ───────────► cancelled
           └── 队列孤儿 (>24h) ────► failed (QueueOrphanTimeout)
```

- 终态（`success` / `failed` / `cancelled`）严格不可逆。
- `PipelineRunner` 运行期间每 30s 刷新 `task.heartbeat_at`；Beat 依据 `heartbeat_at` 判断 Worker 真实存活性，彻底消除“正常跑满 65 分钟被 1 小时定时器误杀”的隐患。

---

## 3. HTTP 接口契约

### 3.1 v3.0 兼容接口（保持字段、状态码、错误体不变）

| 方法 | 路径 | 成功码 | 说明 |
|------|------|--------|------|
| POST | `/api/v1/evaluations` | 202 | 触发单条评测；可选携带 `batch_id`/`batch_name`/`run_index`/`model_name` 归入批次 |
| GET | `/api/v1/evaluations/{id}` | 200 | 统一响应外壳；查询时动态签发 `artifacts` 预签名 URL |
| GET | `/api/v1/health` | 200 | 永不 500；返回 `status`、`docker`、`redis`、`database` 及 `readiness`（镜像与 Skill 就绪度） |

### 3.2 v4.0 新增管理与批次接口

| 方法 | 路径 | 成功码 | 说明 |
|------|------|--------|------|
| POST | `/api/v1/batches` | 202 | 创建批次并批量触发样本（支持显式 `sample_ids` 或按分类/语言筛选 + `repeat_count`） |
| GET | `/api/v1/batches/{batch_id}` | 200 | 返回批次规划的 `sample_ids`、聚合汇总指标（完成率、均分、verdict 分布、总 Token）与逐任务明细 |
| GET | `/api/v1/batches` | 200 | 分页列出历史批次 |
| GET | `/api/v1/evaluations` | 200 | 按 `batch_id` / `status` / `sample_id` 筛选任务列表 |
| POST | `/api/v1/evaluations/{id}/cancel` | 200 | 取消 `queued` 或 `running` 任务并回收容器 |
| GET | `/api/v1/samples` | 200 | 查看已导入的评测样本列表 |

---

## 4. 评测流水线核心约定（Step 0–4）

1. **Step 0（`step0_material.py`）**：编译 `reproduce.sh`；优先从 `data/snapshots/<safe_sample_id>/<commit_hash>/` 复用离线快照；克隆后剥离 `origin` remote 防泄漏。
2. **Step 1（`step1_env_setup.py`）**：预检镜像与 `ci-self-healing` 就绪度（缺失报 `ImageNotReadyError`/`SkillNotReadyError`）；启动带 CPU/内存/PID 限额的 `ci-eval-<task.id>`；**仅注入修复技能**。
3. **Step 2（`step2_reproduce_heal.py`）**：执行 `reproduce.sh` 并记录 `reproduce_failed_before_fix`；调用修复技能（超时不视为失败，记录 `timed_out=True`）；清理常见构建产物后基于锁定 SHA 执行 `git diff --cached <fail_commit>` 生成 `ai_fix.patch`。
4. **Step 3（`step3_patch_eval.py`）**：默认启用 `clean_eval_container=true`，在干净评估容器 `ci-eval-<task.id>-eval` 中先做确定性 `git apply && bash reproduce.sh` 记录 `build_passed_after_fix`，再**延迟注入** `patch-consistency-eval` 执行打分并输出 `.md` + `.json`。
5. **Step 4（`step4_collect_metrics.py`）**：纯本地无网络；优先解析 `patch_consistency.json`（缺失回退 `.md`）；严格按修复技能边界统计 `debug.log` Token 与过程指标；输出 `result/metrics_<sample_id>_<run_id>.yaml` 并归档至 `analysis_report/`。

---

## 5. 镜像与 Skill 占位约定

在真实离线镜像与两个 Skill 尚未补充前：
- `environment/image/README.md` 与 `environment/skills/*/SKILL.md`（带 `status: placeholder`）已就位；
- `runtime.mode=docker` 时，系统会在预检阶段以清晰的 `ImageNotReadyError` / `SkillNotReadyError` 阻止盲跑；
- `runtime.mode=mock` 时，使用 `MockContainerRuntime` 完整演练并验证 5 阶段流水线、批次聚合、指标落库与产物整理全链路。

---

## 6. 变更记录

| 版本 | 日期 | 变更 |
|------|------|------|
| v1.0 | 2026-12-28 | 初版（分文件深度规格） |
| v2.0–v2.1 | 2026-12-29 | 精简为单文件契约导向规格 |
| v3.0 | 2026-12-29 | 去除内部环境专用信息，改为通用描述 |
| v4.0 | 2026-12-29 | 架构分层重构；新增 `eval_batch` 表与批次 API；心跳租约替代 1h 硬超时；动态预签名 URL；`fail_commit` 基准 diff；干净评估容器与确定性门禁；镜像/Skill 占位预检与 Mock 运行时 |
