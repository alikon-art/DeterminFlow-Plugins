# CLI Agents Plugin

DeterminFlow CLI 会话运行时插件，通过 Core `src.extension_api` 注册本机 CLI 委托执行适配器。

## 使用说明

- 需要 DeterminFlow v2.0.0 或更高版本。
- 各家 CLI 需要使用者自己安装和登录。DeterminFlow v2 的桌面安装包不带各家 CLI 程序。
- DeterminFlow 只调用 Provider 配置里 `cli_path` 指向的官方 CLI 本体，不读取登录凭据。登录由官方 CLI 自己完成和保存，
  插件通过 CLI 的状态命令或协议核对登录状态；Antigravity 另外检查令牌文件是否存在，不读取内容。
- CLI 进程会继承 DeterminFlow 进程的环境变量。如果其中设置了厂商的 API Key，CLI 可能改用它登录和计费。
  Grok Build 会话去掉 `GROK_`、`XAI_` 开头的变量，Antigravity 会话去掉 `GEMINI_`、`GOOGLE_`、`AGY_` 开头的变量。
- 是否符合各家的使用条款，由使用者自己负责。

## 当前适配器

| 运行时类型 | `cli` 取值 | 显示名 | 计量方式 | 底层依赖 |
|---|---|---|---|---|
| `cli_claude` | `claude` | `Claude Code` | `subscription` | `claude-agent-sdk==0.2.179` |
| `cli_codex` | `codex` | `Codex` | `subscription` | `codex app-server`（CLI 0.172.0 或更高） |
| `cli_grok` | `grok` | `Grok Build` | `subscription` | `grok agent stdio`（CLI 1.0.62 或更高） |
| `cli_cursor` | `cursor` | `Cursor` | `subscription` | `cursor-agent acp`（CLI 2026.10.16 或更高） |
| `cli_antigravity` | `antigravity` | `Antigravity` | `subscription` | `agy acp`（CLI 1.5.1 或更高） |

Codex 使用 app-server 的 JSON-RPC 标准输入输出接口。会话放通权限、不启用 Codex 沙箱，
并关闭 Codex 自带的子代理。Claude Code 会话使用 `bypassPermissions` 权限模式。

## 运行平台

支持 macOS 和 Linux。Windows 的代码已经写好，目前只有模拟测试，尚未在 Windows 机器上运行，也没有用真实账号验证。

Windows 上的差异：

- 自动查找 CLI 时先找 `.exe`，再找 `.cmd` 和 `.bat`。npm 安装的 `.cmd` 经 `cmd.exe` 启动。
- Claude Code 只支持官方安装器安装的 `claude.exe`，因为 `claude-agent-sdk` 拒绝启动 `.cmd` 和 `.bat`。
  已用 npm 安装的，请改用官方安装器，或在供应商配置里填写 `claude.exe` 的完整路径。
- CLI 在后台启动，不弹控制台窗口。结束会话时先关闭标准输入并等待，仍未退出就用 `taskkill` 强制结束整棵进程树。
  中途也会尝试发送 CTRL_BREAK，但它只对共用控制台的进程有效，通常送不到 CLI。
- 模型探测给出的登录命令需要在 PowerShell 中运行。
- 账号目录的访问权限沿用上级目录，不设置 `0700`。Antigravity 也不检查目录的所有者和权限。
- Cursor 仍只通过 `HOME` 隔离账号目录。它在 Windows 上是否读取 `HOME` 尚未核实，可能会用到个人目录里的配置。

## 专用目录和多账号

每个 CLI 账号在 DeterminFlow 中配置一个 Provider。DF 按 `<上级目录>/<provider_id>`
生成账号目录，启动和探测都使用同一个目录。服务进程可通过下表的环境变量设置上级目录。

| CLI | 默认上级目录 | 上级目录覆盖 | CLI 进程使用的变量 |
|---|---|---|---|
| Codex | `~/.codex-determinflow` | `DF_CODEX_HOME` | `CODEX_HOME` |
| Claude Code | `~/.claude-determinflow` | `DF_CLAUDE_HOME` | `CLAUDE_CONFIG_DIR` |
| Grok Build | `~/.grok-determinflow` | `DF_GROK_HOME` | `GROK_HOME` |
| Cursor | `~/.cursor-determinflow` | `DF_CURSOR_HOME` | `HOME` |
| Antigravity | `~/.antigravity-determinflow` | `DF_ANTIGRAVITY_HOME` | `GEMINI_HOME` |

配置模型后先运行模型探测。在运行 DF 的机器上执行探测给出的登录命令，再次探测确认登录。
选择 Provider 下的模型即可选定账号。当前会话使用该账号目录内的外部会话记录，额度用尽后由用户手动选择账号。
在大小写不敏感的文件系统上，Provider ID 需要避免仅大小写不同。

Cursor 是例外。macOS 上的 Cursor Provider 各自保存设置和会话记录，通过系统钥匙串共用一次登录。

从旧版升级时，Codex、Claude Code 和 Grok Build 需要在新账号目录重新登录一次。旧共用目录根下的登录和
会话记录留在原处，DF 使用新账号目录。旧文件由用户自行决定是否删除，插件不会移动或删除任何凭据文件。
新建上级目录和账号目录的权限为 `0700`，登录凭据由官方 CLI 管理。

## 各适配器配置

### Codex

请将全局指令、自定义 MCP 和其他插件留在个人 Codex 配置里。
DF 会话关闭记忆读写、钩子、应用连接器、插件同步和 Skill 提示，禁用启动时发现的用户 Skill，
并默认停用插件，只为官方 Computer Use（电脑操控）插件保留显式启用项。工作目录中的项目指令照常加载，
联网搜索使用实时模式。Codex 0.172.0 仍会枚举系统用户目录下的 Skill 元数据。

电脑操控开关保持开启。干净的 CLI 主目录不会自动安装电脑操控运行时，0.172.0 的官方桌面运行时使用额外的
`cua_repl` MCP，当前 DF 会话只接入 DF 工具桥，电脑操控尚不可用。

### Claude Code

DF 会话仅加载项目设置和项目指令，关闭自动记忆、钩子、账号同步的插件和 Skill、应用连接器及
Chrome 集成，并禁用 Skill 工具。MCP 仅接入 DF 工具桥，保留 Claude 原有的联网搜索。

### Grok Build

Grok 会话通过 ACP 使用独立进程，放通工具权限，保留基础工具和联网搜索。标准项目指令文件遵循 Grok 的工作目录信任设置。

DF 会话关闭 Claude、Cursor 等兼容导入、Skill 扫描、全局附加规则、记忆、子代理、插件及官方市场自动安装。
DF 在专用目录的 `config.toml` 维护隔离设置与停用清单。Grok 启动前检查配置来源，遇到无法禁用的原生钩子、
全局指令或规则文件时拒绝启动。MCP 仅启用 DF 工具桥，并在开始执行前确认连接成功。

### Cursor

在 Core 的本机 Provider 配置中设置 `cli = "cursor"`，并将 `cli_path` 指向
`cursor-agent` 的实际执行路径，例如 `/path/to/cursor-agent`。macOS 上的
`cursor` 是桌面入口。模型使用 Cursor CLI 的模型 ID，可带方括号参数，例如
`claude-opus-4-8[context=1m,effort=high]`。

macOS 上沿用平常的 `cursor-agent login`。DF 在启动和探测前把各账号目录中的 `Library/Keychains`
链接到系统账户的钥匙串目录，由 Cursor 自行使用已有登录。
若同名路径已经存在且不是正确的符号链接，Cursor 运行时会报告冲突并保留原路径。
如果 Cursor 报告钥匙串保存失败，请勿按 Cursor 提示删除钥匙串项。

适配器把账号目录设为 Cursor 进程的 `HOME`。它隔离 Cursor 按主目录读取的个人规则、Skill、自定义 Agent、钩子、
插件、连接器、MCP 和本地记忆。启动继承已有环境变量，
因此 Cursor 的显式目录覆盖（如 `CURSOR_CONFIG_DIR`、`CURSOR_DATA_DIR` 或 `XDG_CONFIG_HOME`）
应避免指向个人目录或多个 Provider 共用的目录。项目自带的指令、钩子、MCP、Skill 和 Agent 照常生效，DF 工具桥
加入项目 MCP。项目 MCP 保留 Cursor 原有的审批状态。基础工具和联网搜索保留。

- Cursor 服务端按账号注入 User Rules（个人规则），客户端无法关闭。适配器在 DF 提示中要求忽略这些规则，属于提示层的软隔离。
- Cursor 服务端会把内置 Skill 同步到专用主目录的 `.cursor/skills-cursor`，这是已知限制。

Cursor 的内置子代理目前按 Core 例外保留。DF 在新会话首条输入前附加提示，要求委派使用
`create_sub_session`。Cursor 子代理的任务和状态作为工具事件展示，内部委派由 Cursor 管理。

## 会话名称

DF 直接使用 CLI 自己维护的会话名称。用户在 DF 里改过名的会话始终显示用户起的名称。

| CLI | 名称来源 |
|---|---|
| Antigravity | 首轮结束后推送的 ACP `session_info_update` |
| Grok Build | ACP `session_info_update`，或 Grok 自己的 `session_summary_generated` |
| Claude Code | 界面模式会自动起名，SDK 模式不会。DF 在新会话首轮请求 `generate_session_title`，名称同时写入 Claude Code 自己的记录 |
| Codex | 不自动起名。用户在终端里改过名时，恢复会话会带回 `thread.name` |
| Cursor | 不采用。Cursor 按完整输入起名，而 DF 的系统指令排在最前，所有会话都会得到同一个名称 |

没有名称的会话显示首条消息的开头。

## 工具返回的图片

五家运行时都声明 `tools.images`，表示能接收工具返回的图片。这项能力需要 DeterminFlow 2.0.2 或更高版本；
在更早的 2.0.x 上不声明，插件其他功能照常使用。

会话记录和事件只保留工具返回的文字，不含图片数据。结果只有图片时记为“[图片]”。

- Grok 和 Antigravity 会在文字后各补一行图片说明，记录时去掉，工具文字里的图片引用才能被 Core 解析。
- Cursor 2026.12.15 遇到带图片的结果只报告成功，不返回文字和图片。

## 边界

- 仅依赖 Python 标准库、`claude-agent-sdk`、`src.extension_api` 及本包自身模块，不导入 Core 内部实现。
- `register(registrar)` 仅完成运行时声明登记，不做任何本机 I/O 或子进程探测。
- 某家 CLI 未安装或未登录时仅影响该运行时的可用性，不会导致 Plugin 降级。

## 本地测试

```bash
AI_COMPANY_CORE_ROOT=/path/to/determinflow \
  /path/to/determinflow/.venv/bin/python -m pytest plugins/cli-agents/tests -q
```

## License

本插件使用 [Sustainable Use License 1.0](LICENSE)。
