# 浏览器

让 Agent 操作用户电脑上真实的 Chrome：打开网页、读取内容、点击、填写、截图。浏览器使用独立的数据目录，登录状态会保留，不影响用户平时用的 Chrome。

需要 DeterminFlow 2.0.2 或更高版本，支持 macOS 和 64 位 Windows。需要已安装 Chrome；Windows 上没有 Chrome 时用 Edge，也可以在插件设置里填写浏览器程序路径。

## 使用前请了解

- **Agent 会用这个浏览器里的登录状态操作网页。** 你在里面登录过的网站，Agent 都能以你的身份打开、点击和填写。只登录你愿意交给 Agent 操作的账号。插件在工具说明里要求 Agent 遇到登录、验证码或付款时停下来请你处理，但这只是提示，不是强制限制。
- 网页内容可能含有误导 Agent 的文字。工具结果会注明内容来自网页、不是用户的指令，但不能保证模型不受影响。
- Agent 读到的网页文字和截图会发送给会话所用模型的供应商。
- 浏览器运行时，这台电脑上的其他程序也能通过本机端口控制它。

## 安装

1. 在 DeterminFlow 的插件页安装「浏览器」，重启后生效。Full 安装包已经带有这个插件。
2. 打开一个会话，在右侧栏切到「浏览器」页签，点“从 GitHub 下载”获取 agent-browser。
3. 下载完成后浏览器会自动启动，以后点“启动”即可。需要登录的网站，点“真实窗口”在 Chrome 窗口里登录。

### agent-browser

[agent-browser](https://github.com/vercel-labs/agent-browser) 是 Vercel Labs 发布的开源程序（Apache-2.0），不随本插件或 DeterminFlow 安装包分发，只在你点下载后才获取：

- 来源是它的官方发布页 [v0.45.1](https://github.com/vercel-labs/agent-browser/releases/tag/v0.45.1)，版本固定，不会自动更新。
- 大小约 22 到 25 MB。下载后核对文件大小和 SHA-256，不一致就删除、不使用；之后每次启动 DeterminFlow 后首次使用前也会重新核对。
- 固定的文件名、大小和 SHA-256 写在 [`component.py`](determinflow_plugin_browser/backend/component.py)。

## 组成

| 部分 | 说明 |
|---|---|
| Chrome | 用户电脑上安装的那一个，不带窗口启动，再在后台打开窗口 |
| agent-browser | 操作浏览器的程序，也提供画面面板 |
| 转发 `relay.py` | 独立进程，在 agent-browser 和 Chrome 之间拦下会抢前台的指令；网页自己打开新标签页把 Chrome 带到前台时，立刻切回原来的窗口。它同时盯着后端：后端一退出，就正常关闭 Chrome、停掉 agent-browser，再自己退出 |

agent-browser 按程序文件名认自己的进程，存放时不能改名，否则它停不掉自己的面板。

## 数据

都在本机，位于 DeterminFlow 数据目录的 `plugins/data/browser/`：

| 位置 | 内容 |
|---|---|
| `profile/` | 浏览器数据：登录状态、Cookie、浏览记录、缓存 |
| `screenshots/` | 截图的临时文件，读取后立即删除 |
| `bin/` | 下载的 agent-browser |
| `browser.json`、`relay.json`、`agent-browser.json` | 运行记录和配置 |

agent-browser 的套接字路径不能太长，所以另外放在用户目录的 `.df-browser/`。

清除数据：在「浏览器」页签的“更多”菜单里选“清除浏览器数据…”。插件先正常关闭浏览器，再删除 `profile/` 和 `screenshots/`，所有网站的登录状态、Cookie 和浏览记录都会删除，不能恢复；下载的组件保留。已经发送给会话的截图和文字属于会话记录，不会随之删除。

卸载插件不会删除这些数据。要彻底删除，先清除数据并卸载插件，重启 DeterminFlow 后再手动删除 `plugins/data/browser/` 和 `.df-browser/`。

## 页面

`ui/` 是会话右侧栏「浏览器」页签的静态页，没有框架，也不引用外部资源。上方嵌入 agent-browser 自带的面板，下方是输入栏；下载、启动、被占用、出错等状态共用同一块区域。

- 面板在 768 像素以上会变成三栏，所以它的宽度最多 767，页签更宽时用 CSS 等比放大。
- 面板里用不了输入法，中文在输入栏里打。回车把文字送到网页当前的焦点；输入栏空着时，回车是在网页里按回车。送不到时文字会放回输入栏，后面排队的也不再送。
- 面板自己的「New session」启动不了浏览器，只会报错。「Close all sessions」「Close session」「Kill session」只断开 agent-browser，Chrome 不受影响；下一次读取状态时自动接回，并换一个面板地址，页面据此重新加载面板。

## 工具

`browser_open`、`browser_snapshot`、`browser_click`、`browser_click_at`、`browser_fill`、`browser_type`、`browser_press`、`browser_select`、`browser_scroll`、`browser_wait_text`、`browser_wait_load`、`browser_get_text`、`browser_screenshot`、`browser_back`、`browser_tab_list`、`browser_tab_new`、`browser_tab_switch`、`browser_tab_close`。

- 只在普通会话里可用，工作流会话会被拒绝。
- 同一时间只有一棵会话树能用。停用 10 分钟后自动释放，页面开着时不释放。用户可以在页签里让出，也可以在另一个会话的页签里接手。
- 只能打开 http 和 https 网址。
- `browser_click_at` 只认最近一次截图。截图之后换了网页、滚动了或改了窗口大小，都要重新截图。
- 截图还需要会话所用的模型支持图片。

失败原因（`error.reason`）：

| 类别 | 原因 |
|---|---|
| 不能使用 | `workflow_unsupported`、`session_missing`、`browser_in_use`、`platform_unsupported`、`core_outdated` |
| 需要用户处理 | `component_missing`、`browser_missing`、`profile_in_use`、`browser_start_failed` |
| 参数或页面 | `argument_invalid`、`element_not_found`、`option_not_found`、`tab_not_found`、`fill_mismatch`、`screenshot_required`、`screenshot_outdated` |
| 执行结果 | `wait_timeout`、`action_timeout`、`navigation_failed`、`action_failed` |

## 页面接口

前缀 `/api/plugins/browser`，只接受本机访问，并拒绝其他网页发来的请求。

| 接口 | 说明 |
|---|---|
| `GET /status?session=` | 状态、下载进度、画面面板地址、当前标签页；`owner` 是使用者，`owner.mine` 表示就是这个会话；`released` 表示这个会话手动让出后还没有再用 |
| `POST /download` | 开始下载组件，进度从 `/status` 读 |
| `POST /start` `{session?, take_over?}` | 在后台启动，进度从 `/status` 读；被别的会话占用时返回 409，`take_over` 为 `true` 时接手 |
| `POST /input` `{session?, text}` | 把文字送到当前标签页的焦点，空字符串按回车；最多 10000 字，内容不写日志，也不出现在错误信息里 |
| `POST /presence` `{session?, visible}` | 页面开着时定时报告，建议每 10 秒一次 |
| `POST /release` | 手动释放使用权 |
| `POST /focus` | 把真实窗口调到最前；没有在运行时返回 409 |
| `POST /clear` `{session?}` | 关闭浏览器并清除数据；被别的会话占用、浏览器没有退出或文件删不掉时返回 409 |

新对话还没有会话时不传 `session`，之后带 `session` 的报告会把使用权归到那个会话。409 的 `detail` 里有 `reason` 和给用户看的 `message`。

## 已知限制

- 不支持 Linux。
- DeterminFlow 2.0.2 之前的版本没有「浏览器」页签，也不能把截图交给模型。
- 只接受本机访问：从其他设备打开 DeterminFlow 时不能使用浏览器页签。
- 所有会话共用一份浏览器数据，不能按会话分开登录。
- 网页自己打开新标签页时，Chrome 可能短暂出现在前台，随后切回原来的窗口。
- 画面面板来自 agent-browser，界面是英文。

## 检查

自动测试不需要 Chrome：

```bash
AI_COMPANY_CORE_ROOT=/path/to/determinflow \
  /path/to/determinflow/.venv/bin/python -m pytest plugins/browser/tests -q
```

改动页面后，在 DeterminFlow 的会话右侧栏里看一遍：浅色和深色、320 到 1200 宽、放大后点击的位置、中文输入、两个会话互相接手、清除数据。改动进程管理、转发或升级 agent-browser 后，要在 macOS 和 Windows 上各跑一次真机检查：

```bash
python plugins/browser/tests/live_check.py <agent-browser 程序> <空的临时目录>
```

加上 `--raise-window` 会多检查一项“把真实窗口调到最前”，这一项会抢前台。

## License

本插件使用 [Sustainable Use License 1.0](LICENSE)。agent-browser 不包含在本插件中，适用它自己的许可证。
