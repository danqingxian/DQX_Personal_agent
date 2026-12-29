# DQX 的云电脑、浏览器和 Mac

主聊天里只有一个助手。查结构化数据时，它可以直接用 API。需要看窗口、操作桌面或继续开发一个项目时，它调用 `cloud_desktop`。用到主人的 Mac 时，先配对，再为助手授权。三条路径共用 DQX 的对话、审批和工具记录。

## 从入口找实现

| 入口 | 用途 | 从哪里读 |
|---|---|---|
| 主聊天的云电脑 `/api/desktop` | 看 Linux 桌面、接管和交还，开发持久项目 | [主聊天装配](../dqx/app/main.py)、[模型工具](../dqx/app/cloud_tools.py)、[控制权](../dqx/app/cloud.py)、[实时画面](../web/src/views/CloudDesk.tsx) |
| `browser_*` 和 `hand_over` | 每个助手自己的 Playwright 浏览器，按网页控件操作，登录时可交给主人 | [浏览器工具](../dqx/app/takeover.py)、[客户端](../dqx/hands/browser.py)、[浏览器进程](server.cjs) |
| 设置里的服务器浏览器 `/api/computer` | 离线查看任务资料、摘录段落、练习接管。关闭即丢弃窗口 | [任务资料](../dqx/app/pages/computer/)、[离线浏览器](desk/) |
| 我的 Mac `/api/computers` | 配对、绑定和撤销设备。助手只能使用已授权的工具 | [设备管理](../dqx/app/computers.py)、[Mac 程序](mac/)、[独立中继](../dqx/link/server.py)、[客户端说明](../desktop/README.md) |

## 跟一次云电脑操作

[动作定义](protocol.py)由模型工具、[审批策略](../dqx/harness/policy.py)和项目服务共用。主助手在主聊天收到主人的请求后，按操作的实际目标执行。

- **桌面输入**走 [Display](../dqx/hands/cloud.py)。普通点击只切换可识别的标签或打开已核对的公开链接。向前台窗口键入、双击和指定位置的实际点击需要确认。
- **项目操作**走 [broker](broker.py) 的控制套接字。列出、新建和打开项目从 [projects.py](projects.py) 看。文件读写和依赖替换在临时容器里运行 [project_worker.py](project_worker.py)。构建和常驻服务的生命周期由 [workloads.py](workloads.py) 管理，应用经 [私有网关](gateway.py) 预览。
- **接管**会暂停后续动作，已经启动的服务和构建继续运行。交还时控制版本递增。当前任务要先成功取得新截图，再提出下一步。交接前的审批和还在生成的预览都不能驱动新窗口。结果不明的动作交给运行时核实。

桌面上的 `/work` 是桌面卷。项目里的 `/work` 只挂载指定项目，跨对话保留。DQX 的 `read_file` 和 `write_file` 使用服务端工作区。三处文件彼此独立。继续开发时用 `projects` 找项目名，再用 `write`、`run`、`serve` 或 `status`。

## 配置与验证

桌面需要 `DQX_DESKTOP_SOCKET`、支持图像的模型、`DQX_MODEL_VISION=1` 和主助手的 `cloud_desktop` 权限。项目还需要 `DQX_COMPUTER=1`、挂载的项目盘和应用转发服务。详见[部署说明](../deploy/cloud/README.md)。

在仓库根目录运行以下命令。项目测试用临时目录运行文件操作，模拟 Docker 的服务生命周期。桌面测试用模拟显示服务和真实 SQLite 验证接管与恢复。

```sh
uv run pytest -q tests/test_cloud.py tests/test_project.py tests/test_browser.py tests/test_desk_broker.py
npm --prefix computer ci
node --test computer/server.test.cjs
```

设置 `CHROME` 为本机 Chrome 可执行文件的路径，可同时运行浏览器控件可见性测试。

## 单独验证 Mac 中继

生产入口是 `python -m dqx.link.server --devices /var/lib/dqx-link/devices.json`，单元和升级步骤见[部署说明](../deploy/cloud/README.md#可选的-mac)。[客户端连接](../dqx/link/relay.py)和[中继服务](../dqx/link/server.py)共用[控制帧定义](../dqx/link/frames.py)。中继管理登记和转发，DQX 和 Mac 在两端完成配对与消息解密。

源码目录下运行 `uv run python -m evals.link`，会在临时目录启动独立中继进程，验证配对、双向调用、10 MiB 消息、停机重连和撤销。测试使用临时设备和回环端口，无需已配对的 Mac。
