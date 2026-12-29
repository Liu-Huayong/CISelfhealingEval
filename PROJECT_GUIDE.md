# CI 自愈评测工程导读（从零看懂整个项目）

> **本文档定位**：不是枯燥的接口规格书（规格看 `Architecture.md`），也不是纯启动手册（命令看 `README.md`）。
> 它是给**刚接手、想彻底弄明白“这个项目是怎么组织的、代码是怎么跑起来的”**的工程师准备的导读地图。

---

## 一、30 秒建立全局心智模型

一句话概括这个工程在干什么：

> **把历史 CI 编译/单测失败的案子打包成“考题”（`tasks.jsonl`），每次考试给 AI 单独开一间干净考场（Docker 容器），让 AI 现场复现报错并修复，再换一间干净阅卷室给 AI 的补丁打分，最后把成绩、Token 花费和全过程日志记入成绩单（数据库 + Web 控制台）。**

整套系统由 **4 个核心角色**协作完成：

```mermaid
flowchart LR
    U["用户 / 前端页面 / 触发脚本"] -->|HTTP 请求| API["API 服务<br/>(FastAPI + 内置 Web 界面)"]
    API -->|1. 建批次与任务行| DB[("数据库<br/>PostgreSQL / SQLite")]
    API -->|2. 扔进异步队列| Q["任务队列<br/>Celery+Redis / 本地线程池"]
    Q -->|3. 领取任务| W["Worker 执行器"]
    W -->|4. 编排 5 阶段流水线| P["Pipeline 流水线<br/>Step 0 → Step 4"]
    P -->|5. 开隔离容器做复现/修复/评估| C["评测容器<br/>Docker / Mock 沙箱"]
    W -->|6. 写指标与状态| DB
    W -->|7. 存补丁与日志| S3["产物存储<br/>S3 对象存储 / 本地目录"]
    B["Beat 定时巡检"] -->|8. 清理心跳失活任务| DB
```

**为什么要拆成“API + 队列 + Worker”而不是直接在接口里跑？**
因为 AI 修一个大工程往往要花 10~60 分钟。HTTP 接口必须 1 秒内返回 `202 Accepted`（给你一张“取号小票”），真正耗时的容器评测由后台 Worker 慢慢干，前端或脚本拿着小票定时轮询进度即可。

---

## 二、如果只有 15 分钟，按这 6 个文件顺序读代码

不要从头到尾挨个点文件！按下面 **6 步路线**读完，你就能掌握 90% 的核心脉络：

| 阅读顺序 | 文件路径 | 看完后你能懂什么 |
| :--- | :--- | :--- |
| **第 1 站** | `src/ci_eval/domain/models.py` | **最重要！** 看懂全系统仅有的 4 个核心实体（样本、批次、任务、指标）以及状态机。 |
| **第 2 站** | `src/ci_eval/config.py` | 看懂所有配置从哪来、如何一键切换“本地 Mock 模式”与“生产 Docker+PG+Celery 模式”。 |
| **第 3 站** | `src/ci_eval/service/app.py` | 看懂整个后端服务启动时是怎么把“数据库、队列、容器、Worker、前端页面”组装到一起的。 |
| **第 4 站** | `src/ci_eval/service/routes.py` | 看懂对外暴露了哪些 HTTP 接口（触发、查进度、查批次、看日志、重试、取消）。 |
| **第 5 站** | `src/ci_eval/service/worker.py` | 看懂后台拿到一个 `task_id` 后，怎么管状态、调流水线、存结果、清理僵尸任务。 |
| **第 6 站** | `src/ci_eval/pipeline/runner.py` | 看懂真正的 5 阶段评测（Step 0 → Step 4）是如何串联、发心跳和兜底删容器的。 |

---

## 三、项目目录全景地图

### 顶层目录：区分“代码、配置、环境资产、运维脚本、测试”

```text
CI-Selfhealing-Eval/
├── src/ci_eval/             # 【核心代码】整个框架的 Python 源码（含内置前端）
├── tests/                   # 【自动化测试】不依赖外部服务，0.3 秒全量验证框架
├── sql/init.sql             # 【数据库建表】PostgreSQL 4 张表幂等 DDL
├── config/                  # 【配置模板】真实配置不入 Git，复制 *.example.yaml 填值
│   ├── service.example.yaml     # 数据库/Redis/S3/Docker 配额/超时配置模板
│   └── user_config.example.yaml # 代码平台/LLM 模型/Agent 账号配置模板
├── environment/             # 【外部评测资产】目前为占位，后续补齐镜像和 Skill 放这里
│   ├── image/                   # 放离线 Docker 评测镜像 .tar
│   └── skills/
│       ├── ci-self-healing/         # AI 修复技能（Step 1 注入）
│       └── patch-consistency-eval/  # 补丁评估技能（Step 3 延迟注入）
├── scripts/                 # 【常用运维脚本】
│   ├── trigger_batch.py             # 命令行一键发起整批评测并轮询汇总
│   ├── generate_settings.py         # 由 user_config.yaml 生成容器内 settings.json
│   └── cleanup_orphan_containers.py # 兜底清理宿主机残留的 ci-eval-* 容器
├── tasks.jsonl              # 【评测数据集】一行一条失败案例（服务启动时自动导入 DB）
├── Dockerfile               # 后端服务容器构建文件
├── docker-compose.yml       # 生产一键拉起 5 服务（PG/Redis/API/Worker/Beat）
├── pyproject.toml           # 依赖声明、pytest/ruff/mypy 工程配置
├── README.md                # 快速启动与补齐资产指南
├── Architecture.md          # v4.0 权威架构与接口契约规格书
└── PROJECT_GUIDE.md         # 本文档：面向工程师的源码导读
```

### 核心源码 `src/ci_eval/`：严格的 5 层架构

```mermaid
flowchart TD
    L5["第 5 层：service/ + web/<br/>对外入口（HTTP API、前端控制台、Worker、Celery/Beat）"]
    L4["第 4 层：pipeline/<br/>核心业务（Step 0 → Step 4 评测流水线 + 指标采集）"]
    L3["第 3 层：runtime/<br/>执行底座（容器运行时 Docker/Mock + 异步队列 Celery/Local）"]
    L2["第 2 层：storage/<br/>数据落地（数据库 SQLite/PG + 产物存储 S3/本地）"]
    L1["第 1 层：domain/ + config.py + logging_utils.py<br/>基础契约（纯数据模型、HTTP Schema、配置、日志工具）"]

    L5 --> L4
    L5 --> L3
    L5 --> L2
    L4 --> L3
    L4 --> L1
    L3 --> L1
    L2 --> L1
```

**本框架最重要的一条红线（设计铁律）**：
> **`pipeline/`（第 4 层）绝对不允许 `import` 数据库或 HTTP 路由！**
>
> 流水线每跑完一步，只通过一个极小的回调接口 `PipelineObserver`（`on_step_start` / `on_step_complete` / `on_heartbeat`）往外喊一声，由外层的 `service/worker.py` 负责写数据库。
> **好处**：你可以把 Step 0~4 当作纯本地脚本单独调试和写单测，完全不用起数据库和消息队列；换数据库也一行流水线代码都不用动。

各包文件明细：

| 目录 | 文件 | 一句话职责 |
| :--- | :--- | :--- |
| **基础层** | `config.py` | 读 YAML + 环境变量，做密码 URL 转义、路径解析与超时逻辑校验 |
| | `logging_utils.py` | 初始化统一日志格式；提供 `TaskLogger` 把单个任务日志写入 `pipeline.log` |
| **`domain/`** | `models.py` | 4 个核心 dataclass（`DatasetSample`/`EvalBatch`/`EvalTask`/`TaskMetrics`）和进度推导逻辑 |
| | `schemas.py` | FastAPI 请求校验与响应序列化模型（Pydantic v2） |
| **`storage/`** | `repository.py` | 定义 `EvaluationRepository` 抽象接口，提供 `SQLiteRepository` 和 `PostgresRepository` 两套实现 |
| | `artifacts.py` | 产物上传 S3（失败回退本地路径）；DB 只存 `s3://bucket/key`，查询时动态签发预签名 URL |
| **`runtime/`** | `container.py` | 资产预检（镜像/Skill 是否占位）；提供 `DockerCLIRuntime` 和 `MockContainerRuntime` |
| | `queue.py` | 异步派发抽象；提供 `LocalThreadQueue`（本机线程池）和 `CeleryTaskQueue`（生产 Redis） |
| **`pipeline/`** | `context.py` | `PipelineContext`（集中管理单任务所有宿主机文件路径）与 `DiagnosticRecorder`（写 `diagnostic.json`） |
| | `step0_material.py` | 编译 `reproduce.sh`；优先复用本地快照缓存，无缓存时 `git clone` 并剥离 `origin` 防作弊 |
| | `step1_env_setup.py` | 校验镜像与修复 Skill → 启动容器 `ci-eval-<id>` → **仅注入 `ci-self-healing`** |
| | `step2_reproduce_heal.py` | 跑 `reproduce.sh` 录错 → 调 AI 修复 → 基于 `fail_commit` 生成 `ai_fix.patch` |
| | `step3_patch_eval.py` | 默认新起干净评估容器做确定性构建校验 → **此时才注入 `patch-consistency-eval`** 打分 |
| | `step4_collect_metrics.py` | 优先解析 `patch_consistency.json` + 修复日志 + 补丁行数 → 输出 `metrics_*.yaml` 并整理产物 |
| | `runner.py` | 按 0→4 顺序跑完整个流水线，挂后台心跳线程，失败抢救日志，`finally` 必删容器 |
| **`service/`** | `app.py` | `ServiceContainer` 组装全部依赖；`create_app()` 创建 FastAPI、导入 `tasks.jsonl`、挂载前端页面 |
| | `routes.py` | 所有 `/api/v1/*` HTTP 路由（单任务、批次、排障日志/文件、重试、取消、健康检查） |
| | `worker.py` | `EvaluationWorker`：领取任务执行流水线、落库指标/产物；`reclaim_stale_tasks()` 回收失活任务 |
| | `celery_app.py` | 生产 Celery 实例，配置 `celery` 和 `cleanup` 双队列以及 Beat 10 分钟定时任务 |
| **`web/`** | `index.html` / `styles.css` / `app.js` | 零构建纯原生前端控制台，由 FastAPI 直接挂载在 `/` |

---

## 四、跟着一次请求，看懂全链路怎么运转

假设你在前端点击了 **「发起整批评测」**（或者命令行执行了 `scripts/trigger_batch.py`），下面是代码里真实发生的每一步调用：

```mermaid
sequenceDiagram
    actor User as 前端 / trigger_batch.py
    participant Route as service/routes.py
    participant Repo as storage/repository.py
    participant Queue as runtime/queue.py
    participant Worker as service/worker.py
    participant Runner as pipeline/runner.py
    participant RT as runtime/container.py

    User->>Route: POST /api/v1/batches (选样本+批次名+模型名)
    Route->>Repo: create_batch(eval_batch) 落批次快照
    loop 每个选中样本 × repeat_count
        Route->>Repo: create_task(status=queued, batch_id=...)
        Route->>Queue: enqueue_evaluation(task_id)
    end
    Route-->>User: 202 Accepted (返回 batch_id 与 poll_url)

    Queue->>Worker: execute_task(task_id)
    Worker->>Repo: mark_running(task_id) 原子抢占
    Worker->>Runner: run(sample, task, observer)

    Note over Runner,RT: 后台心跳线程每 30s 刷新 heartbeat_at
    Runner->>RT: Step 0 准备快照与 reproduce.sh
    Runner->>RT: Step 1 起容器 + 仅注入 ci-self-healing
    Runner->>RT: Step 2 复现失败 + AI 修复 + diff fail_commit
    Runner->>RT: Step 3 干净容器校验 + 延迟注入评估技能打分
    Runner->>Runner: Step 4 采集 17 项指标 → metrics.yaml + 整理产物
    Runner->>RT: finally: 清理所有容器（除 keep_container=true）

    Runner-->>Worker: 返回 PipelineRunResult (metrics + 产物路径)
    Worker->>Repo: save_metrics() + mark_success(artifacts)

    User->>Route: GET /api/v1/batches/{batch_id} (每 4s 轮询)
    Route->>Repo: 查批次 + 任务列表 + 指标汇总
    Route-->>User: 进度条、平均分、Verdict 分布、逐任务明细

    User->>Route: 点击某任务 → GET .../diagnostic & .../files/pipeline.log
    Route-->>User: 返回每步耗时 + 在线日志 / Diff 高亮内容
```

### 几个设计巧思（看懂它们就懂了架构为什么这么写）

1. **为什么 Step 3 要延迟注入评估技能，还默认新起一个干净容器？**
   - 防止 AI 修复时提前看到“评分标准/答案”（防作弊）；
   - 防止 AI 在 Step 2 里改坏容器环境或留下垃圾文件，干扰 Step 3 对补丁的真实门禁复现验证。
2. **为什么 Step 2 用 `git diff --cached <fail_commit>` 而不是 `git diff HEAD`？**
   - AI 在容器里权限很高，如果它顺手执行了 `git commit`，`HEAD` 会前移导致 `git diff HEAD` 变成空的。锚定 Step 0 锁死的 `fail_commit` SHA 就能 100% 拿到完整改动。
3. **为什么用 `heartbeat_at` 而不是“超过 1 小时算超时”？**
   - 修复 + 评估最长可能跑 85~105 分钟。靠心跳线程每 30 秒续租：正常跑 90 分钟不会被 Beat 误杀；万一 Worker 真崩溃了，5 分钟收不到心跳立刻被 Beat 精准回收并清理容器。

---

## 五、数据库 4 张表是怎么串起来的？

所有表定义都在 `sql/init.sql`，逻辑关系非常直观：

```mermaid
erDiagram
    dataset_sample ||--o{ task : "1 个样本可被重复评测多次"
    eval_batch ||--o{ task : "1 个批次包含 N 个任务"
    task ||--o| metrics : "成功后产出 1 条 17 项指标"

    dataset_sample {
        text id PK "样本唯一ID (如 demo/compile-error-001)"
        text category "一级分类"
        text subcategory "二级分类"
        text task_language "语言"
        jsonb reproduce_build "复现构建指令"
    }

    eval_batch {
        uuid id PK "批次唯一ID"
        text name "人工可读批次名"
        jsonb sample_ids "规划包含的全部样本ID快照"
        int total_tasks "计划任务总数"
        jsonb metadata "模型名/Skill版本/实验标签"
    }

    task {
        uuid id PK "单次执行UUID"
        text dataset_sample_id "所属样本"
        uuid batch_id "所属批次 (单条触发可为空)"
        int run_index "同批次同样本第几次跑 (pass@k)"
        text status "queued/running/success/failed/cancelled"
        text current_step "当前步骤"
        text failed_step "失败步骤"
        timestamptz heartbeat_at "Worker 存活心跳"
        jsonb artifacts "s3://引用 或 本地相对路径"
    }

    metrics {
        uuid task_id PK "关联 task.id"
        text verdict "CONSISTENT / PARTIALLY_CONSISTENT / INCONSISTENT"
        float score "0-100 分"
        int total_tokens "总 Token"
        int interaction_round_count "交互轮数"
        bool reproduce_failed_before_fix "修前复现确实失败"
        bool build_passed_after_fix "修后干净容器构建通过"
    }
```

**怎么回答“这批一共测了哪些样本，谁还没过？”**
- `eval_batch.sample_ids` 存了这批**原本规划的全部样本清单**；
- `task.batch_id = eval_batch.id` 关联出每个样本的具体执行记录；
- `metrics.task_id = task.id` 关联出成功任务的分数和 Token。

---

## 六、一套代码如何无缝切换“开发演练”与“生产集群”？

框架对 3 个外部依赖做了**适配器抽象**，只需要改 `config/service.yaml` 或环境变量，不用改一行业务代码：

| 抽象能力 | 配置项 | 本机开发 / 演练模式（零依赖） | 生产部署模式（`docker-compose.yml`） |
| :--- | :--- | :--- | :--- |
| **数据库** | `database.backend` | `sqlite`（单文件 `data/ci_eval.sqlite3`） | `postgres`（PostgreSQL 16 + `sql/init.sql`） |
| **异步队列** | `queue.backend` | `local`（进程内 `LocalThreadQueue` 线程池） | `celery`（Redis 7 + Celery Worker/Beat 双队列） |
| **容器运行时** | `runtime.mode` | `mock`（`MockContainerRuntime` 临时目录模拟） | `docker`（`DockerCLIRuntime` 真实容器 + 资源限额） |
| **产物存储** | `s3.enabled` | `false`（回退 `data/evaluations/...` 相对路径） | `true`（上传 S3，查询时动态签发预签名 URL） |

当前由于离线评测镜像和两个 Skill 还未填入，你可以用 `sqlite + local + mock` 跑通并验收全部框架流程与前端控制台；等资产补齐后，切换成 `postgres + celery + docker` 即可直接上线。

---

## 七、运行后磁盘上生成了什么？出错先看哪里？

每个任务在 `data/evaluations/task_<安全化样本ID>/<task_uuid>/` 下有完全独立的目录：

```text
data/evaluations/task_demo_compile-error-001/<task_uuid>/
├── pipeline.log              # 【排障第一入口】每一步起止、耗时、退出码、报错摘要全在这
├── diagnostic.json           # 机器可读的各阶段状态、耗时(ms)与关键字段
├── project/                  # 失败 commit 的代码快照（保留本地，不上传 S3）
├── golden.patch              # 人工参考补丁
├── reproduce.sh              # 由 reproduce_build 编译出的构建复现脚本
├── result/
│   └── metrics_<sample>_<task_id>.yaml   # 17 项核心指标 YAML 归档
└── analysis_report/          # 整理好的过程与报告副本（前端排障器直接读这里）
    ├── ai_fix.patch              # AI 生成的修复补丁
    ├── error.log                 # 修复前运行 reproduce.sh 的报错日志
    ├── debug.log                 # AI 修复过程交互日志
    ├── analysis-fix.md           # AI 根因分析说明
    ├── patch_consistency.md      # 补丁一致性评估报告（人工读）
    ├── patch_consistency.json    # 补丁一致性评估报告（程序读）
    └── eval_debug.log            # 评估阶段调试日志
```

**排障推荐顺序**：
1. 打开前端控制台 `http://localhost:8000` → 进入「任务与排障」点击失败任务；
2. 先看顶部的**红色错误诊断框**（直接告诉你挂在 `Step ?`、错误类型与原因）；
3. 切到 **`pipeline.log`** 标签看完整时间线；
4. 若挂在 Step 2 看 `error.log` / `debug.log`；若挂在 Step 3 看 `eval_debug.log` / `ai_fix.patch`；
5. 修复环境或配置后，直接点右上角 **「重跑一次」** 按钮复测。

---

## 八、后续改造速查手册（“我想改 X，去哪改？”）

| 你想做的事情 | 需要改的文件 / 目录 |
| :--- | :--- |
| **补齐离线评测镜像** | 把 `.tar` 放进 `environment/image/`（参考 `environment/image/README.md`），零改代码 |
| **补齐两个 AI Skill** | 替换 `environment/skills/ci-self-healing/` 和 `patch-consistency-eval/`，去掉 `SKILL.md` 里的 `status: placeholder` |
| **接入内网 Git / MR CLI 精准获取成功 commit** | 修改 `src/ci_eval/pipeline/step0_material.py` 中的 `_clone_from_remote()` |
| **调整 `codeagent` 调用参数或日志解析格式** | 调用命令在 `step2_reproduce_heal.py` / `step3_patch_eval.py`；日志解析在 `step4_collect_metrics.py` 的 `parse_repair_debug_log()` |
| **新增一个评测指标** | 1. `sql/init.sql` 加列 → 2. `domain/models.py` (`TaskMetrics`) & `schemas.py` 加字段 → 3. `storage/repository.py` 读写该列 → 4. `step4_collect_metrics.py` 采集计算 |
| **新增一个 HTTP 接口** | 1. `domain/schemas.py` 定义请求/响应模型 → 2. `service/routes.py` 加路由 → 3. `tests/test_api.py` 补单测 |
| **调整前端展示或加新按钮** | 直接改 `src/ci_eval/web/` 下的 `index.html` / `styles.css` / `app.js`（刷新浏览器即生效，无需打包构建） |
| **修改超时预算或容器 CPU/内存限额** | 改 `config/service.yaml` 中的 `timeouts` / `runtime` 字段（或用环境变量覆盖），无需改代码 |
