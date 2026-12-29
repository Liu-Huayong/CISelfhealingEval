# CI 自愈评测系统 — 设计思路与架构审视文档

> **文档目的**：本文档专门用于**架构评审与设计挑刺**。
> 与说明“契约是什么”的 `Architecture.md`、说明“代码在哪里”的 `PROJECT_GUIDE.md` 不同，本文档重点回答三个问题：
> 1. **为什么这样设计**（核心取舍与被放弃的备选方案）？
> 2. **系统依赖哪些关键不变量**（破坏哪条会出事故）？
> 3. **当前设计还有哪些刻意妥协、边界风险与待改进点**（方便评审者直接审视）？

---

## 一、设计目标与明确的反目标（对齐评审标准）

评判一个设计是否合理，必须先对齐它的边界与目标：

### 1.1 核心设计目标（Must Have）
1. **评测结果可信、无污染**：AI 在修复阶段看不到评估标准、看不到远端人工修复提交；评估阶段在干净环境做确定性构建校验，不被修复阶段遗留的脏环境误导。
2. **长任务高可靠、不泄漏资源**：单次评测耗时 10~110 分钟，期间遇到 Worker 崩溃、队列抖动、人工取消、任务超时，必须做到状态准确落库、诊断日志可抢救、Docker 容器必回收。
3. **批次级实验管理与可对比性**：支持脚本或前端一次触发整批样本，能从数据库精确反查“该批次规划了哪些样本、谁成功/失败/漏跑、用了什么模型与 Skill 版本”。
4. **易理解、易测试、可渐进式落地**：在离线镜像与真实 Skill 尚未补齐阶段即可完整验证框架链路；框架与具体基础设施（SQLite/PostgreSQL、Local/Celery、Mock/Docker、Local/MinIO）解耦。
5. **开箱即用的排障闭环**：出错无需登录服务器翻目录，在 Web 控制台即可看到每阶段耗时、报错摘要、完整 `pipeline.log`、构建日志、AI 日志和彩色补丁 Diff，并支持一键重跑。

### 1.2 明确的反目标（当前刻意不做，避免过度设计）
- 不做复杂的多租户 RBAC 与鉴权体系（定位内网评测工具，对外暴露交由反向代理/网关统一鉴权）；
- 不做独立的 React/Vue 前端构建链（避免引入 Node.js 编译维护成本）；
- 不做任务优先级队列、动态限流与多机调度器（现阶段依赖 Celery 并发上限 + `prefetch=1` 即可）；
- 不做在线 CI 平台回调与自动提 MR（系统定位是**离线评测平台**，不是线上自愈机器人）。

---

## 二、核心架构决策记录（ADR）与权衡审视

下面逐条拆解本工程的 **10 个关键设计决策**。每条均列出“为什么这么做、放弃了什么方案、以及存在的代价/审视点”。

---

### ADR-01：为什么采用 `API + 异步队列 + Worker` 解耦，而不是 FastAPI `BackgroundTasks`？

- **背景**：单次 CI 自愈评测包含代码克隆、编译构建、多轮 LLM 工具调用与二次评估，耗时长达 10~110 分钟。
- **我们的方案**：API 请求仅完成参数校验、DB 落 `queued`、投递消息队列，1 秒内返回 `202 Accepted`；耗时执行全部交由独立 Worker 进程（生产为 Celery Worker，本机为有界 `ThreadPoolExecutor`）。
- **放弃的方案**：
  - 同步 HTTP 请求：必然触发网关/客户端超时；
  - FastAPI `BackgroundTasks`：与 Web 进程绑定，API 重启或滚动发布直接杀死正在跑的 40 分钟评测，且无法水平扩展多台 Worker。
- **关键细节与容错**：
  - 在 `POST /api/v1/evaluations` 和 `POST /api/v1/batches` 中采用 **“先落 DB，再入队；入队失败立即回写 `failed (QueueDispatchError)`”**（见 `service/routes.py:_dispatch_or_fail`），防止 Redis 瞬断留下永久 `queued` 僵尸行。
- **评审审视点**：
  - 当前 `create_batch` 是一条条创建任务并入队，若一批 100 个样本在第 50 条时 Redis 断开，前 49 条已入队，第 50 条标失败并返回 503。**是否需要改成“整批任务全入库后批量派发，并允许对未派发任务补偿重投”？**（值得根据未来单批规模评估。）

---

### ADR-02：为什么强制 5 层单向依赖，且 `pipeline/` 严禁访问数据库和 HTTP？

```text
service/ + web/  ──►  pipeline/  ──►  runtime/  ──►  domain/ + config.py
      │                                                    ▲
      └──────────────► storage/ ───────────────────────────┘
```

- **背景**：评测流水线（Step 0~4）是最常改、最难测的核心逻辑。如果把 SQL/ORM 代码直接揉进 Step 0~4，会导致改一次脚本就必须起 PostgreSQL + Redis 才能调试。
- **我们的方案**：
  - `pipeline/` 内部零 DB、零 API、零 Celery 依赖；
  - 所有进度推进、心跳续租、取消检测都通过极简协议 `PipelineObserver`（4 个回调方法）向外部 `service/worker.py` 通知；
  - `step4_collect_metrics.py` 更是纯本地无网络函数，同时提供独立 CLI（`ci-eval-metrics`）。
- **放弃的方案**：在每个 Step 里直接 `session.commit()` 更新任务表（短期少写一个回调类，但长期高度耦合、测试极其痛苦）。
- **评审审视点**：
  - 边界非常干净，唯一代价是 `EvaluationWorker` 多了一层 `_RepositoryObserver` 适配胶水代码（约 20 行），收益远大于成本。

---

### ADR-03：为什么通过接口抽象支持两套运行态（零依赖演练 vs PostgreSQL+Celery+Docker+MinIO）？

- **背景**：当前项目的离线评测镜像和两个 Skill 仍处于空缺阶段，且研发本机可能不想每次写单测都启动全套 Docker Compose。
- **我们的方案**：对 3 类重型外部依赖定义统一抽象接口：
  - `EvaluationRepository` → `SQLiteRepository` / `PostgresRepository`
  - `TaskQueue` → `LocalThreadQueue` / `CeleryTaskQueue`
  - `ContainerRuntime` → `MockContainerRuntime` / `DockerCLIRuntime`
- **收益**：
  - 24 个全链路单元测试在 0.3 秒内零外部依赖跑完；
  - 在无镜像/无 Skill 的当下也能跑通前端、批次、流水线、指标采集全流程；
  - 切回 `docker` 模式时，内置 `check_assets_readiness()` 与 `ImageNotReadyError` / `SkillNotReadyError` 明确拦截占位资产，绝不产生隐晦报错。
- **代价与审视点**：
  - **`SQLiteRepository` 与 `PostgresRepository` 存在约 400 行结构相似的手写 SQL**（主要是 `?` vs `%s` 和 `::jsonb` 差异）。每次改表结构需要同步改两处 + `sql/init.sql`。如果未来字段频繁变更，**建议考虑收口到 SQLAlchemy Core 或保留纯 Postgres + 仅用测试容器做集成测试**。

---

### ADR-04：为什么把数据库从 3 张表升级为 4 张表（新增 `eval_batch`）且用逻辑外键？

- **背景**：离线评测的常态是“脚本一次性触发几十上百条样本，横向对比不同模型或不同 Skill 版本”。原 3 表设计缺少批次概念，只能靠时间窗口猜哪些任务是一批，并发跑两组实验直接混淆。
- **我们的方案**（`sql/init.sql`）：
  1. 新增 `eval_batch` 表，用 `sample_ids (JSONB)` **显式快照本次批次规划包含的所有样本**，用 `metadata (JSONB)` 记录模型名、Skill 版本、重复次数等实验维度；
  2. `task` 表增加可空 `batch_id`、`run_index`（支持 `pass@k`）、`heartbeat_at`、`model_name`、`timed_out`，**完全兼容老的单条 `POST /api/v1/evaluations`**；
  3. 同时支持两种批次触发：整批 `POST /api/v1/batches`，以及外部并发脚本携带同一 `batch_id` 调用单条 `POST /api/v1/evaluations`（后端自动 `ensure_batch_with_sample` 归组）。
- **为什么采用逻辑外键而非物理 `FOREIGN KEY`？**
  - 延续原规格契约，便于历史数据归档、样本清理或批量重导时不受级联锁表约束；由应用层校验样本存在性并建立显式查询索引（`idx_task_batch_id`、`idx_task_status_heartbeat` 等）。
- **评审审视点**：
  - `eval_batch.sample_ids` 是 JSONB 冗余快照，若外部并发脚本反复 `ensure_batch_with_sample`，Postgres 分支已加 `SELECT ... FOR UPDATE` 行锁防并发丢写，但高频单条并发触发同批次时该行可能成为轻微锁热点；推荐脚本优先使用一次性 `POST /api/v1/batches`。
  - 当前缺少 Alembic 等数据库 Schema 版本迁移机制，后续演进表结构需手动维护 `ALTER TABLE` 脚本。

---

### ADR-05：评测可信度与防作弊设计（延迟注入 + 干净评估容器 + 确定性门禁）

这是评测系统最核心的领域设计，专门防范 **Data Leakage（数据泄漏）** 和 **Environment Contamination（环境污染）**：

1. **防偷看答案**：
   - Step 0 克隆并 checkout 失败 commit 后立即 `git remote remove origin`，剥离远端仓库引用；
   - Step 1 **只注入修复技能 `ci-self-healing`**，严禁提前注入评估技能 `patch-consistency-eval`（已在单元测试中做断言守护）。
2. **防脏环境污染评估**：
   - Step 3 默认开启 `clean_eval_container=true`，新起独立干净容器 `ci-eval-<id>-eval`，重新拷入原始失败快照和 `ai_fix.patch`，避免 AI 在 Step 2 篡改环境变量、依赖缓存或残留诱导文件污染评估。
3. **补齐确定性硬指标**：
   - 不只依赖 Step 3 的 LLM-as-a-Judge 打分，还在 Step 2 记录 `reproduce_failed_before_fix`（验证复现确实失败），在 Step 3 干净容器内执行 `git apply && bash reproduce.sh` 记录 `build_passed_after_fix`（验证补丁客观能否编过）。
4. **结构化数据优先**：
   - Step 4 优先解析结构化的 `patch_consistency.json`，仅在其缺失时回退正则解析 `patch_consistency.md`，降低解析脆弱性。

- **评审审视点（重点关注！）**：
  - **容器网络出口尚未做白名单隔离**：评测容器在 Step 2 需要访问 LLM 网关，目前使用 Docker 默认网络。如果公司内网 Git 平台/MR 页面与 LLM 网关网络互通，具备 `--dangerously-skip-permissions` 权限的 Agent 理论上仍可能 `curl` 内网 MR 偷看人工提交！**生产上线时强烈建议配合独立 Docker network + 出口白名单代理（仅放行 LLM 网关与依赖制品库，封禁 Git/MR 域名）**。
  - **Step 3 干净容器代价**：每个任务多起一次评估容器并多跑一次 `reproduce.sh` 门禁验证。对于编译需 15 分钟的超大型 C++/Java 仓库会增加评估总耗时（配置项 `runtime.clean_eval_container` 已支持按需开关权衡）。

---

### ADR-06：补丁提取的安全边界（锚定 `fail_commit` + 不误删受跟踪源码）

- **背景**：AI 修复过程中可能自己执行 `git commit`（导致 `git diff HEAD` 变空），也可能产生大量编译产物（导致 `git add -A` 把几十 MB 二进制打进补丁）。
- **我们的方案**（`step2_reproduce_heal.py`）：
  1. 用 `git clean -fdX` 清理 `.gitignore` 声明的忽略产物；
  2. 对常见构建目录（`target`、`build`、`dist` 等），先用 `git ls-files --error-unmatch` 检查，**仅删除未被 Git 跟踪的目录**，绝不误删仓库自带的受跟踪目录；
  3. 用 Step 0 锁定的原始 SHA 执行 `git diff --cached <fail_commit>`，无视 AI 中途是否执行过 `git commit`。
- **评审审视点**：
  - 若 AI 在子模块目录（如 `module-a/target/`）生成了未写入 `.gitignore` 的构建产物，当前顶层目录列表清理不到。后续可评估按语言/构建框架扩展清理规则，或要求离线镜像/样本仓库具备合理的 `.gitignore`。

---

### ADR-07：三重超时与心跳租约机制（为什么废弃“1 小时静态超时”？）

- **原架构痛点**：原规格一边给流水线配置 105 分钟软超时 / 110 分钟硬超时，一边又让 Beat 把 `running > 1 小时` 的任务直接杀掉，导致长任务必被误杀；而真崩溃的 Worker 又要苦等 1 小时才回收。
- **我们的方案（三道防线）**：
  1. **防线 1 — 心跳租约（快发现崩溃）**：`PipelineRunner` 后台线程每 30 秒刷新 `task.heartbeat_at`；Worker 进程 OOM/被杀后，超过 300 秒无心跳即被 Beat 精准识别并回收；
  2. **防线 2 — 任务硬上限（防活锁死循环）**：即使心跳线程存活，只要 `started_at` 超过 `task_hard_time_limit_seconds`（110 分钟），Beat SQL（`heartbeat_at < cutoff OR started_at < hard_cutoff`）依然会强制回收；
  3. **防线 3 — Celery 软超时即时捕获**：`celery_app.py` 捕获 `SoftTimeLimitExceeded` 立即删容器落 `WorkerTimeout`；且启动时校验数学不变量：
     $$\text{Step2} + \text{Step3} < \text{SoftLimit} < \text{HardLimit} < \text{Broker VisibilityTimeout}$$
- **评审审视点**：
  - **心跳线程与主线程解耦的微妙点**：如果子进程 `docker exec` 卡死（未超过单步超时），心跳线程仍会正常续租直到单步超时或到达 110 分钟硬上限。这是符合预期的，因为单步已有明确 `timeout_seconds`（Step 2 默认 45 分钟，Step 3 默认 40 分钟）。

---

### ADR-08：MinIO 产物存储设计（稳定引用 + 动态预签名 + 跨节点回读）

- **背景**：直接把带过期时间的预签名 URL 写入数据库，几天后历史任务链接全部 403 失效；且容器部署下内部地址（`http://minio:9000`）与宿主机浏览器地址（`http://localhost:9000`）不同。
- **我们的方案**（`storage/artifacts.py`）：
  - 客户端强制 `addressing_style="path"` + `signature_version="s3v4"`，兼容本地与容器 MinIO，支持自动建桶；
  - 数据库 `task.artifacts` 只存永久稳定的 **`s3://{bucket}/tasks/{id}/...`**；
  - 上传用 `endpoint_url`，查询接口返回时用 `public_endpoint_url` 实时签发预签名 URL；
  - MinIO 不可用时绝不阻塞评测主流程，静默降级为本地相对路径；
  - 排障文件读取接口（`/api/v1/evaluations/{id}/files/{key}`）支持**本地优先、缺失自动回退从 MinIO 读取**，无缝适配多机分布式 Worker。
- **评审审视点**：
  - 每次 `GET /api/v1/evaluations` 列表查询都会对返回的每条带 `s3://` 引用的任务做本地签名计算（HMAC-SHA256，纯 CPU 本地计算不发网络请求，速度很快，无需担心网络放大）。

---

### ADR-09：最小权限安全（API 不挂 `docker.sock`）与分布式健康检查

- **背景**：如果给暴露 HTTP 端口的 API 容器挂载 `/var/run/docker.sock`，一旦 API 出现漏洞就等同于宿主机 root 逃逸。
- **我们的方案**：
  - `docker-compose.yml` 中仅 `worker` 挂载 `/var/run/docker.sock`，`api` 和 `beat` **绝不挂载**；
  - 分布式 Celery 模式下，API 的 `/api/v1/health` 检测到无本地 `docker.sock` 时，改为通过 `celery_app.control.ping(timeout=1.5)` 探测是否有活跃 Worker 在线；
  - 取消任务时，API 先将 DB 置为 `cancelled`，Worker 在步骤间感知并退出，同时 Beat 定时巡检会兜底清理残留的已取消任务容器。
- **评审审视点**：
  - 分布式模式下调用 `POST /cancel` 取消一个正在执行 `Step 2`（45 分钟）的任务时，因为 API 没有 `docker.sock`，当前容器不会在 1 秒内被立刻 `docker rm -f`，而要等当前步骤结束或下一轮 Beat 巡检（最多 10 分钟）清理。**如果需要秒级强杀运行中任务，可在 `cleanup` 队列增加一个 `kill_task_container(task_id)` 的异步指令由 API 发给 Worker 立刻执行。**

---

### ADR-10：内置零构建 Web 控制台 + 离线排障体验

- **我们的方案**：原生 HTML/CSS/JS（`src/ci_eval/web/`）直接由 FastAPI 挂载于 `/` 和 `/static/`，零外部 CDN（纯内网离线可用）、零 Node.js 编译。
- **安全与体验保障**：
  - 在线文件查看接口采用严格**白名单键名映射**（`_ALLOWED_INSPECT_FILES`），物理上杜绝 `../` 路径穿越，并限制单次返回最大 512KB；
  - 所有任务固定落盘 `pipeline.log`，串联 5 阶段起止、耗时、退出码与失败摘要；
  - 列表接口采用 `ORDER BY created_at DESC` 最新在前 + 批量 `get_samples_map` / `get_metrics_map` 消除 N+1 查询；
  - 前端 4 秒自动刷新时检测输入框焦点与划词选中，不打断用户搜索日志和复制报错。
- **评审审视点**：
  - 目前前端不支持多批次横向指标对比图表（如模型 A vs 模型 B 按 `category` 分组的柱状图/差异表），后续积累多组实验数据后很值得扩展一个“实验对比视图”。

---

## 三、系统关键不变量（评审可逐条验证）

如果未来修改代码破坏了以下任意一条，系统就会出现严重缺陷：

| # | 系统不变量 | 代码守护位置 |
| :--- | :--- | :--- |
| 1 | **超时不等式**：`step2 + step3 < soft_limit < hard_limit < queue.visibility_timeout` 且 `heartbeat_interval < heartbeat_stale` | `config.py:AppConfig.validate()` |
| 2 | **终态不可逆**：`success` / `failed` / `cancelled` 写入后，任何并发迟到的更新不得覆盖终态 | `repository.py` SQL `WHERE status IN ('queued', 'running')` |
| 3 | **评估技能严禁提前注入**：Step 1 容器内绝不可出现 `patch-consistency-eval` | `step1_env_setup.py` + `tests/test_pipeline.py` |
| 4 | **容器必清理**：无论正常、失败或异常，`-eval` 容器必删；主容器除 `keep_container=true` 外必删 | `pipeline/runner.py:finally` + `worker.py:reclaim_stale_tasks` |
| 5 | **凭据零泄漏**：密码 URL 编码入 DSN；敏感配置被 `.gitignore` 拦截；日志不打印密码与完整预签名 URL | `config.py` + `.gitignore` + `artifacts.py` |
| 6 | **路径安全**：样本 ID 含 `/` 时必须经 `sanitize_sample_id()` 安全化；文件查看接口仅允许白名单 Key | `domain/models.py` + `service/routes.py` |

---

## 四、已知局限与待演进清单（主动暴露给评审）

在当前 v4.0 版本中，以下 **6 项问题已知但尚未实现**，建议评审时确认优先级：

1. **评测容器网络出口隔离**（安全 / 防作弊，**高优先级**）：生产部署需限制评测容器仅能访问 LLM 网关与依赖镜像源，封禁代码托管/MR 平台地址。
2. **本地磁盘空间治理**（运维，**高优先级**）：`data/evaluations/*/project/` 含完整代码与 `.git`，目前不会自动清理，大规模评测需增加按时间/磁盘水位的 LRU 清理任务。
3. **Step 0 企业内网代码托管对接**（功能，**中优先级**）：当前 `_clone_from_remote()` 走通用 `git clone` 并退化用 `HEAD` 生成 `golden.patch`；实际接入内网平台时需补齐查 MR + 定位第一个成功 pipeline commit 的 CLI 适配，并把首次拉取结果自动写入 `data/snapshots/` 缓存复用。
4. **取消运行中任务的秒级强杀**（体验，**中优先级**）：分布式 Celery 模式下，建议增加 `ci_eval.kill_container` 任务，由 API 在 `/cancel` 时立刻通知 Worker 强杀容器。
5. **评估阶段（Step 3）自身成本与跨模型 Token 口径**（评测科学性，**中优先级**）：当前 `metrics` 表只统计修复阶段 Token，未记录评估阶段 LLM 开销与费用（USD/CNY），且未归一化不同厂商 `input_tokens` 是否包含 `cache_read_tokens` 的口径差异。
6. **数据库迁移与仓储代码去重**（可维护性，**低优先级**）：引入 Alembic 管理表变更；若长期只用 PostgreSQL，可考虑简化双数据库维护成本。

---

## 五、架构评审检查清单（Review Checklist）

评审会议上可以直接围绕以下问题逐一质询与决策：

- [ ] **评测公平性**：Step 2 容器网络是否能访问内网 Git/MR？是否需要配套代理白名单？
- [ ] **评测可信度**：`reproduce_failed_before_fix == False`（复现脚本在失败 commit 居然成功了）的样本，应该标记任务失败、还是标记为 `INVALID_SAMPLE`？
- [ ] **性能与吞吐**：`clean_eval_container=true` 对大型仓库带来的二次编译耗时是否可接受？并发数（默认 2）与宿主机 CPU/内存配额（单容器 4C/8G）是否匹配目标机器？
- [ ] **数据留存**：本地 `data/evaluations` 需要保留几天？MinIO Bucket 是否配置生命周期自动过期策略？
- [ ] **批次语义**：单任务重试（`/retry`）把新任务挂回原 `batch_id` 并递增 `run_index`，在统计批次平均分时，是按“全部成功运行平均”，还是“每个样本只取最新一次结果”？
- [ ] **部署安全**：对外暴露给团队访问时，前置网关（Nginx / SSO）鉴权如何接入？是否需要为危险操作（如取消他人任务、勾选 `keep_container`）加权限控制？
- [ ] **镜像与 Skill 接入**：真实 `codeagent` 的 `debug.log` 实际事件格式（JSON 行 vs 文本正则）是否与 `step4_collect_metrics.py:parse_repair_debug_log` 对齐？真实 `patch-consistency-eval` 的 `--json` 输出 schema 是否与 `parse_evaluation_report` 一致？
