# CI 自愈评测系统（v4.0 重构版）

面向 AI CI 自愈 Agent 的**离线评测框架**：在隔离容器中复现 CI 构建失败 → 运行 AI 修复技能 → 在干净容器中做确定性门禁校验与一致性评估 → 采集 17 项核心指标并归档产物。

> **文档导航**：
> - 第一次看代码 → [PROJECT_GUIDE.md](PROJECT_GUIDE.md)（目录地图、调用链时序图、ER 图、15 分钟阅读顺序）
> - 架构评审与设计审视 → [DESIGN_RATIONALE.md](DESIGN_RATIONALE.md)（10 条核心设计决策 ADR、取舍分析、已知风险与评审清单）
> - 契约与实现规格 → [Architecture.md](Architecture.md)（接口、表结构、流水线与验收标准）
>
> 当前处于**框架先行**阶段：`environment/image/*.tar`（评测镜像）与两个 Skill（`ci-self-healing`、`patch-consistency-eval`）以占位形式保留，框架支持在 `mock` 模式下完整演练全链路；后续补齐镜像与 Skill 即可直接切换 `docker` 模式投入生产评测。

---

## 1. 一眼看懂代码结构

代码按“人脑心智模型”划分为 **5 个单向依赖的清晰层次**（位于 `src/ci_eval/`）：

```
src/ci_eval/
├── config.py                # 统一配置加载（YAML + 环境变量 + 超时约束校验 + 密码 URL 编码）
├── domain/                  # 【第 1 层：领域模型】纯数据契约，零外部依赖（读懂这里就懂全系统）
│   ├── models.py            #   DatasetSample / EvalBatch / EvalTask / TaskMetrics / 状态机
│   └── schemas.py           #   HTTP 请求/响应 Pydantic 模型（100% 兼容 v3.0 + 扩展批次接口）
├── storage/                 # 【第 2 层：持久化】数据库与对象存储
│   ├── repository.py        #   EvaluationRepository 接口 + SQLite（零依赖）+ PostgreSQL（生产）
│   └── artifacts.py         #   S3 懒加载上传 + 本地回退 + 查询时动态签发预签名 URL
├── runtime/                 # 【第 3 层：基础设施适配】容器与任务队列
│   ├── container.py         #   资产完备性预检 + DockerCLIRuntime（带资源限额）+ MockContainerRuntime
│   └── queue.py             #   LocalThreadQueue（零依赖）+ CeleryTaskQueue（生产）
├── pipeline/                # 【第 4 层：5 阶段纯流水线】绝不直接读写 DB/API，只通过回调汇报进度
│   ├── context.py           #   PipelineContext / DiagnosticRecorder / PipelineObserver
│   ├── step0_material.py    #   Step 0: 生成 reproduce.sh + 离线快照缓存复用 / Git 克隆
│   ├── step1_env_setup.py   #   Step 1: 镜像加载 + 仅注入 ci-self-healing（严禁提前注入评估技能）
│   ├── step2_reproduce_heal.py  # Step 2: 复现失败 + AI 修复 + 基于 fail_commit 生成 ai_fix.patch
│   ├── step3_patch_eval.py  #   Step 3: 干净容器确定性验证 + 延迟注入 patch-consistency-eval 评估
│   ├── step4_collect_metrics.py # Step 4: 优先解析 JSON 采集 17 项指标 + 整理产物（含独立 CLI）
│   └── runner.py            #   编排 Step 0→4、心跳线程、失败产物抢救、容器必清理
└── service/                 # 【第 5 层：对外服务与调度】
    ├── app.py               #   FastAPI 应用工厂（启动幂等导入 tasks.jsonl）
    ├── routes.py            #   HTTP 路由（单任务、批次、样本列表、取消、健康检查）
    ├── worker.py            #   Worker 执行器 + 基于 heartbeat_at 的过期任务回收
    └── celery_app.py        #   Celery 双队列（celery / cleanup）与 Beat 10 分钟调度
```

---

## 2. 批次评测：如何从数据库确定一个批次包含哪些样本？

在 v4.0 中，数据库从 3 张表升级为 **4 张表**（见 [sql/init.sql](sql/init.sql)）：

| 表名 | 定位 | 关键关系 |
|------|------|----------|
| `dataset_sample` | 评测样本定义（`tasks.jsonl` 导入） | 1 : N `task` |
| `eval_batch` | **新增：评测批次表** | 1 : N `task` |
| `task` | 单次评测任务（新增 `batch_id`、`run_index`、`heartbeat_at`、`model_name`、`timed_out`） | 1 : 0..1 `metrics` |
| `metrics` | 17 项核心指标 + 2 项确定性门禁指标 | — |

### 两种批次触发方式（全覆盖脚本并发场景）

1. **推荐：一次调用整批触发 `POST /api/v1/batches`**
   - 后端先落 `eval_batch`（将本次规划的 `sample_ids` 列表快照存入 `eval_batch.sample_ids`），再批量创建带同一 `batch_id` 的 `task` 行并入队。
   - 可直接使用 [scripts/trigger_batch.py](scripts/trigger_batch.py) 一键触发并轮询汇总进度。
2. **兼容外部脚本并发调用 `POST /api/v1/evaluations`**
   - 外部脚本先生成一个 UUID 作为 `batch_id`，并发请求 `POST /api/v1/evaluations` 时携带相同 `batch_id`（及可选 `batch_name`），后端自动在 `eval_batch` 维护该批次及全部 `sample_ids`。

### 直接查库 SQL 示例

```sql
-- 1. 查看某批次规划包含哪些样本以及每个任务的执行状态与得分
SELECT b.name,
       t.dataset_sample_id,
       t.run_index,
       t.status,
       m.verdict,
       m.score,
       t.failed_step
FROM eval_batch b
JOIN task t ON t.batch_id = b.id
LEFT JOIN metrics m ON m.task_id = t.id
WHERE b.id = '<batch_id>'
ORDER BY t.dataset_sample_id, t.run_index;

-- 2. 查出规划在批次内但尚未成功完成的样本（漏跑/失败排查）
SELECT s.sample_id
FROM eval_batch b,
     jsonb_array_elements_text(b.sample_ids) AS s(sample_id)
WHERE b.id = '<batch_id>'
  AND NOT EXISTS (
      SELECT 1 FROM task t
      WHERE t.batch_id = b.id
        AND t.dataset_sample_id = s.sample_id
        AND t.status = 'success'
  );
```

---

## 3. 快速启动（推荐：本地 PostgreSQL + MinIO）

### 方式 A：Docker 一键拉起 PostgreSQL 16 + MinIO（推荐）

```bash
# 1. 安装生产驱动（含 psycopg[binary] + boto3 + celery + redis）
uv pip install --python .venv/bin/python -e ".[prod,dev]"

# 2. 启动 PostgreSQL 16、MinIO 并自动初始化 Bucket（ci-eval-artifacts）
docker compose up -d postgres minio minio-init
# MinIO 控制台地址：http://localhost:9001（默认账号密码见 docker-compose.yml）

# 3. 启动 API + 前端控制台（连接本地 PostgreSQL + MinIO，当前无镜像/Skill 可先用 mock 模式）
CI_EVAL_DB_BACKEND=postgres \
CI_EVAL_DB_HOST=localhost \
CI_EVAL_DB_NAME=ci_eval \
CI_EVAL_DB_USER=ci_eval_user \
CI_EVAL_DB_PASSWORD=ci_eval_local_pwd \
CI_EVAL_S3_ENABLED=true \
CI_EVAL_S3_ENDPOINT_URL=http://localhost:9000 \
CI_EVAL_S3_BUCKET=ci-eval-artifacts \
CI_EVAL_S3_ACCESS_KEY=minioadmin \
CI_EVAL_S3_SECRET_KEY=minioadmin123 \
CI_EVAL_QUEUE_BACKEND=local \
CI_EVAL_RUNTIME_MODE=mock \
.venv/bin/uvicorn ci_eval.service.app:create_app --factory --host 0.0.0.0 --port 8000

# 4. 打开浏览器访问前端排障工作台：http://localhost:8000
#    或命令行触发整批演练：
.venv/bin/python scripts/trigger_batch.py --name "pg-minio-smoke" --model "demo-model" --wait
```

### 方式 B：全套容器编排（PostgreSQL + Redis + MinIO + API + Worker + Beat）

```bash
docker compose up -d --build
```

### 方式 C：零外部依赖极速演练（SQLite + 本地目录 + Mock）

```bash
CI_EVAL_DB_BACKEND=sqlite \
CI_EVAL_QUEUE_BACKEND=local \
CI_EVAL_RUNTIME_MODE=mock \
.venv/bin/uvicorn ci_eval.service.app:create_app --factory --host 0.0.0.0 --port 8000
```

---

## 4. 后续如何补齐镜像与 Skill（零改代码即插即用）

1. **补齐评测镜像**：将离线 `.tar` 放入 `environment/image/`（详见 [environment/image/README.md](environment/image/README.md)）。
2. **补齐修复技能**：替换 `environment/skills/ci-self-healing/` 下真实 `SKILL.md` 及辅助脚本，并移除 `status: placeholder`。
3. **补齐评估技能**：替换 `environment/skills/patch-consistency-eval/` 下真实 `SKILL.md` 及辅助脚本，并移除 `status: placeholder`。
4. **填写真实配置**：
   - 复制 `config/service.example.yaml` → `config/service.yaml`（设置 `runtime.mode: docker`、`database.backend: postgres`、`queue.backend: celery`）。
   - 复制 `config/user_config.example.yaml` → `config/user_config.yaml`，运行 `python3 scripts/generate_settings.py`。
5. **验收就绪度**：访问 `GET /api/v1/health`，确认 `readiness.image_ready=true` 且两个 Skill 均为 `true` 即可通过 `docker compose up -d` 启动生产集群。

详细架构与接口契约见 [Architecture.md](Architecture.md)。
