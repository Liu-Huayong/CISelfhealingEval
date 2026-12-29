# 评测容器镜像放置说明（当前为空缺占位）

将离线导出的 Docker 评测镜像 `.tar` 文件放置于本目录（例如 `ci-eval-env.tar`）。
本目录下的 `*.tar` 已被 `.gitignore` 忽略，**切勿提交到 Git**。

## 镜像内必须满足的契约

1. **基础工具**：`bash`、`git`、`curl`、CA 证书，以及目标评测语言对应的构建工具链（如 JDK/Maven/Gradle、Node、Python、Go、C++ 等）。
2. **Agent CLI**：`codeagent` 可执行文件位于 `PATH` 中，运行用户为 `codeagent`，配置目录为 `/home/codeagent/.cac`。
3. **目录权限**：`/workspace` 归属 `codeagent` 用户可读写；`codeagent` 可访问工具链与本地镜像源配置。
4. **验证方式**：放入 `.tar` 后，执行 `GET /api/v1/health` 检查 `readiness.image_ready` 变为 `true` 即可。

> 在镜像尚未补齐前，可在 `config/service.yaml` 中将 `runtime.mode` 设为 `mock` 运行全链路框架演练与自动化测试。
