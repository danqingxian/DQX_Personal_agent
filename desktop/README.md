# Mac 客户端

一个窗口，打开的是你服务器上的 DQX，和浏览器里是同一个页面、同一份数据。后端的功能更新后，客户端不用重装。

比浏览器多四样：

- **跟着本地文件更新。** 在「新任务」里选一个文件，之后照常用 Excel 或 Word 改它。存盘后几秒内，新内容会送到服务器。只读你选的那一个，不改它，不收替身和链接，最大 1 MB。
- **系统通知。** 窗口不在前面时，有事等你点头、任务有更新，会弹通知。通知只说有事，不说是什么事。点开直接到那一页。
- **菜单栏常驻。** 关掉窗口，上面两样照旧。点菜单栏的叶子可以重新打开或退出。退出以后就不跟文件、不弹通知了。
- **让 DQX 用这台 Mac 干活。** 需要配置中继，见下文「这台 Mac 当 DQX 的电脑」。

## 装

```sh
npm --prefix web ci && npx --prefix web playwright install chromium
desktop/build.sh
```

做好的应用在 `desktop/dist/DQX.app`，拖进「应用程序」。只支持 Apple 芯片、macOS 14 以上。签名是本机临时签名，没有经过 Apple 公证，拷到别的 Mac 上会被拦。

第一次打开会问服务器地址，和浏览器里用的一样。走 SSH 隧道就填隧道在本机的地址，例如 `http://localhost:8787`。除了这台 Mac 自己，地址必须是 https。进去以后照页面提示填访问令牌。

## 这台 Mac 当 DQX 的电脑

应用在后台起一个电脑程序（仓库里的 `computer/mac/`，Python），经加密链路连回 DQX，等 DQX 来调这台 Mac 的工具。授权后，助手可用 `mac_open` 打开指定应用或在 Safari 打开 HTTPS 地址，用 `mac_choose_text` 请求你选择一份最多 32 KiB 的 UTF-8 文本。文件内容会发给 DQX 和模型。另有 `noop` 用于测量往返时间。交给工程师的活照旧在 DQX 的进程里跑，还不派到 Mac。

网页进入「设置 → 电脑 → 我的 Mac」，展开后生成一次性配对链接，在菜单栏里完成配对。回到网页点刷新，核对配对时间和设备编号末六位，选择要使用该设备的助手与执行方式，再保存。配对不会自动把任务移到这台设备。解绑助手选择「只用 DQX」。撤销设备需单独确认，不能撤回已发生的操作。

服务器需要预先配置[随 DQX 发布的中继](../deploy/cloud/README.md#可选的-mac)（`DQX_LINK_RELAY`，如客户端地址不同另设 `DQX_LINK_PUBLIC`），没有配置时不会生成链接。网页不会保存配对链接，清除显示不会让尚未使用的链接立即失效，生成新链接才会替换它。本地集成测试见 `tests/test_mac_e2e.py`，用发行版中继在本机验证[协议](../docs/CONTRACT.md)和 Mac 程序。跨网络中继及真实 Codex 账号需另行验证。

菜单栏里多了三行：

- **状态。** 还没配对、正在连、已连上、连不上正在重试、DQX 不认这台 Mac 的清单、DQX 已经断开它、另一个电脑程序正在运行。
- **「配对这台电脑…」** 把 DQX 生成的 `dqx://pair?…` 链接贴进来。链接 10 分钟内有效，只能用一次。这台 Mac 在 DQX 那边就叫「Mac」，不报本机的主机名。
- **「断开这台电脑」** 先请 DQX 吊销这台 Mac，再删掉本机的密钥和配对信息。DQX 连不上时照样删，回头在 DQX 那边也把它删掉。之后要用得重新配对。

不管 DQX 那边怎么说，Mac 自己守这几条（[docs/SECURITY.md](../docs/SECURITY.md) 第 5 节）：

- **按编号认活。** DQX 断线后按同一个编号再问，拿到的是记下的结果，不会再跑一遍；同一个编号换了内容，Mac 拒绝。
- **重启不重跑。** 电脑程序重启时，没做完的活记成断在半路。只有做两次也无妨的工具（比如 `noop`），DQX 再问时才重做。
- **听说被吊销，只停不删。** 「已吊销」是转发服务器转来的一句话，没有签名，转发服务器可以冒充。所以电脑程序听到它只停下，密钥和配对信息留着，要删由你点「断开这台电脑」。
- **一次只跑一个。** 同一个目录同时只能有一个电脑程序，第二个马上退出，菜单上显示「另一个 DQX 电脑程序正在运行」。
- **本地留记录。** 在 `~/Library/Application Support/DQX/computer/log.sqlite`，只有你能读。每件活记编号、种类、一句话说明、状态和结果，DQX 发来的参数不记。同一目录里还有这台 Mac 的密钥 `identity.json` 和配对信息 `pairing.json`。

应用从做它的那份代码里起电脑程序：`build.sh` 把仓库的路径写进应用，所以这台 Mac 要装 [uv](https://docs.astral.sh/uv/)，仓库挪了地方要重新 `build.sh`。电脑程序的日志在 `~/Library/Logs/DQX/computer.log`，DQX 不认清单时，原因也记在这里。

不用应用也能在仓库根目录手动跑，`DQX_COMPUTER_HOME` 可以换掉默认的目录：

```sh
uv run --project . python -m computer.mac run            # 每次状态变化打一行 JSON
uv run --project . python -m computer.mac pair 'dqx://pair?…'
uv run --project . python -m computer.mac forget
```

Windows 上用同样的三条命令，没有菜单栏应用。配对后在 DQX 里叫「Windows 电脑」，工具是 `pc_open`（打开浏览器里的 HTTPS 地址，或记事本、计算器、画图）和 `pc_choose_text`（弹出文件框，由你选一份 32 KiB 以内的文本）。密钥和记录在 `%LOCALAPPDATA%\DQX\computer`。

### 让 Codex 当 bot 的大脑

bot 选了 Codex、绑了这台 Mac 以后，电脑程序经 codex-acp 起这台 Mac 上的 Codex，把主人的话交给它，Codex 想好了要调 DQX 的哪个工具或怎么回答，再交回 DQX。要先装 codex-acp，固定这个版本：

```sh
npm i -g @agentclientprotocol/codex-acp@2.16.1 --registry=https://registry.npmjs.org/
```

装在别处时，用 `DQX_CODEX_ACP` 指给电脑程序。没装时，DQX 的电脑列表里这台 Mac 的 runners 写着怎么装，Codex 的 bot 的每一步都失败。

- **每个 bot 一个 Codex。** 每个 Codex 的 bot 在 Mac 上有自己的 codex-acp 进程和工作目录 `~/DQX/<bot 名>`，只有你能读写。Codex 的会话记在 `log.sqlite`，下次接着用。
- **钉死设置。** 每个会话固定用 `gpt-6.3-astra`、推理强度 low、模式 workspace-write（只能改工作目录），人设接在 Codex 自己的说明后面。开新对话和续上旧对话时都重新设一遍，codex-acp 报回来的设置对不上，这一步直接失败，不让 Codex 开工。
- **只能调 DQX 的工具。** Codex 调 DQX 的工具经本机的一个 unix socket（`codex.sock`，只有你能连），每个 codex-acp 进程带一个随机口令。工具不在这一步的清单里、会话不是这个 bot 的，Mac 直接拒绝，不转给 DQX。转过去的调用照旧过 DQX 的闸门，发信这类往外的事先问你。
- **越权就停。** Codex 想做 workspace-write 以外的事（比如改工作目录以外的文件），Mac 拒绝、取消 Codex 的这个 turn，告诉 DQX「Codex 想在 Mac 上做超出权限的事，已拒绝」。
- **断了不重做。** codex-acp 或电脑程序中途退出，这一步记成断在半路，不自动重做，Mac 上可能已经改了东西。Codex 等着的 DQX 工具结果出来以后，作为一条消息交给接着的会话，并告诉它不要再调一次。

## 代码

| 文件 | 内容 |
|---|---|
| `DQX.swift` | 窗口、菜单、文件、通知 |
| `Computer.swift` | 起电脑程序、停了就重开（1 秒起，翻倍到 60 秒）、读它的状态，配对和断开 |
| `App.swift` | 启动入口 |
| `Check.swift`、`check.sh` | 用真窗口对着页面的 mock 走一遍，会闪出一个窗口。给一个地址就对着真服务器走，例如 `desktop/check.sh http://localhost:8788` |
| `icon.cjs` | 用页面里 DQX 的头像画图标 |

页面这一侧在 `web/src/host.ts`。两边只说四句话：`ready`、`pick`、`follow`、`notify`；应用反过来只调一个函数 `dqxFileChanged`。应用只听主窗口里、来自所填服务器的页面。
