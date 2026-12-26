# DeterminFlow Plugins

[`DeterminFlow`](https://github.com/alikon-art/DeterminFlow) 的官方 Plugin 仓库。
Plugin 可以扩展 Workflow、Agent、Prompt、Script Library（脚本库）和模型服务接入，
并由 Core 锁定到具体版本运行。

## 官方案例

| Plugin | 能力 |
|---|---|
| [`bishu-novel`](plugins/bishu-novel) | 无数据库、无 UUID 的本地小说生产流程 |
| [`public-api`](plugins/public-api) | 笔枢公益模型登录、完整模型目录、额度状态、独立公告、余额档位和 Provider（供应商）接入 |
| [`cli-agents`](plugins/cli-agents) | 用本机已安装的 Claude Code、Codex、Antigravity、Cursor、Grok 运行会话，需要 DeterminFlow v2.0.0 或更高版本 |
| [`browser`](plugins/browser) | 让 Agent 操作本机真实的 Chrome：打开网页、读取内容、点击、填写和截图，需要 DeterminFlow v2.0.2 或更高版本 |

## 安装

### 正式发版后的加速分发

每次社区版正式发版，除 Core 仓库同步桌面安装包外，还必须运行本仓库 `CI` 的手动入口：选择公开 `main`，把 `core_ref` 固定为该次 Core Tag 或 Commit，勾选 `publish_registry`。该任务先测试四个官方插件，再构建并验证签名目录及包，最后更新 R2 稳定清单；失败时不得把插件分发标记为完成。

默认手动运行只测试，不发布。发布仅允许在 `main` 且 `R2_DISTRIBUTION_ENABLED=true` 时执行；PR 不持有签名和上传凭据。正式发行还需核对公网 Manifest 的 Commit、签名、归档 SHA-256 与 Plugin 内容摘要。不可变历史对象不会覆盖，Full 旧安装包不跟随插件 `main` 改写。

DeterminFlow 的内置官方来源优先从签名的 R2 Registry（注册表）读取 Catalog 和安装包，
并校验 Registry 签名、Plugin 内容摘要与精确 Git Commit。R2 不可用或校验失败时会自动
回退到 GitHub/Gitee Git 源；自定义第三方来源仍使用 Git。

手动添加本仓库时，在 DeterminFlow 的 Plugin 页面填写：

- Git URL：`https://github.com/alikon-art/DeterminFlow-Plugins.git`
- Ref：精确 Commit 或 Release Tag
- Subdirectory：按需填写 `plugins/bishu-novel`、`plugins/public-api`、`plugins/cli-agents` 或 `plugins/browser`

Core 会检查 Manifest 和资源，锁定精确 Commit，并在重启后启用 Plugin。

Plugin 当前与 Core 同机运行，拥有主进程可用的系统权限。请只安装可信来源，并为重要
工作区建立独立备份。

## License

本仓库源码公开，使用 [Sustainable Use License 1.0](LICENSE)：个人使用和公司内部自用免费；
做进对外的产品或服务需要商业授权，请联系 [alikon.art@qq.com](mailto:alikon.art@qq.com?subject=DeterminFlow%20cooperation)。

各 Plugin 从以下版本起适用该许可证，此前发布的版本仍按 AGPL-3.0-only：

| Plugin | 起始版本 |
|---|---|
| `bishu-novel` | 0.2.3 |
| `public-api` | 0.1.38 |
| `cli-agents` | 0.1.0（首个公开版本） |
| `browser` | 0.1.0（首个公开版本） |
