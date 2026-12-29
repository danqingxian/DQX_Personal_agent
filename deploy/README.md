# 独立部署 dqx-next

目标机使用 systemd、uv 和 Python 3.12。先检查 `systemctl list-jobs`、部署进程和 `sudo ss -lntp`，确认没有在途部署并选一个空闲端口。旧服务的用户、端口、数据目录和单元保持原样。

需要主聊天里的 Linux 云桌面和持久项目时，另按[云电脑部署说明](cloud/README.md)配置。单独开启 `DQX_COMPUTER` 只启动执行服务。连接自己的 Mac 时，在每次切换发行目录后按[可选的 Mac](cloud/README.md#可选的-mac)更新独立中继。中继代码随 `dqx/` 打包。

## 准备

1. 确认 `deploy/install.sh` 中的 Python 是可供服务用户运行的系统级解释器。每个版本独立安装 `.venv`。首次安装前确认 `dqx-next` 用户、同名组、服务名和以下目录尚未被其他应用占用。
2. 在目标机运行 `sudo install -d -m 700 /etc/dqx-next`。用安全方式写入 `/etc/dqx-next/service.env`，属主和组均为 root，权限 0600。不要把值写进命令行、日志或仓库。配置项见下表。
3. 升级前记录 `readlink /opt/dqx-next/current`。如果数据结构有变化，停掉 `dqx-next` 后备份它的数据和配置，另备适配新结构的数据目录。回退时使用对应版本的数据。

| 环境变量 | 内容 |
|---|---|
| `DQX_WEB_DIR` | 单元默认使用 `/opt/dqx-next/current/web/dist`。可在服务配置中覆盖 |
| `DQX_HOST` | `localhost`，只监听本机 |
| `DQX_PORT` | 选定的端口，例如 `18792` |
| `DQX_DATA_DIR` | `/var/lib/dqx-next`，由 systemd 创建 |
| `DQX_TOKEN_SHA256` | 随机访问令牌的 SHA-256 十六进制摘要。原文仅保存在客户端 |
| `DQX_MODEL_BASE_URL` | Anthropic 兼容服务的基址 |
| `DQX_MODEL` | 模型名 |
| `DQX_MODEL_API_KEY` | 模型密钥 |
| `DQX_TIMEZONE` | 可选，日程、免打扰和早报用的时区，默认 `Asia/Singapore` |
| `DQX_TASK_USD` | 可选，一件活最多花多少美元，默认是 `DQX_DAILY_USD` 的四分之一，0 为不限 |
| `DQX_TASK_REPLIES` | 可选，一件活最多几次模型回复，默认 60，0 为不限 |

## 发布

以下命令在本机克隆下来的 Git 仓库中执行。将 `host` 设为已核验主机公钥的 SSH 别名。下列命令只传输已提交的运行文件，目标目录已存在时停止。

```sh
set -eo pipefail
rev=$(git rev-parse HEAD)
(cd web && npm ci && npm run build)
dist=web/dist
dir=/opt/dqx-next/releases/$rev
git archive "$rev" dqx mcp_servers computer deploy pyproject.toml uv.lock \
  ':(exclude)computer/*.test.cjs' |
  ssh -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=yes "$host" \
    "sudo -n install -d -m 755 /opt/dqx-next/releases &&
     sudo -n mkdir -m 755 $dir &&
     sudo -n tar -x --no-same-owner -C $dir"
# 前端发布后，dist 指向与该提交对应的、已构建好的静态文件目录。
if [[ -n ${dist:-} ]]; then
  test -s "$dist/index.html"
  COPYFILE_DISABLE=1 tar -cf - -C "$dist" . |
    ssh -o BatchMode=yes -o StrictHostKeyChecking=yes "$host" \
      "sudo -n mkdir -p $dir/web/dist && sudo -n tar -xf - --no-same-owner -C $dir/web/dist"
fi
ssh -o BatchMode=yes -o StrictHostKeyChecking=yes "$host" "sudo -n $dir/deploy/install.sh"
```

无构建产物时仅提供 API。静态文件和单页应用的回退入口允许匿名读取，不能含有任何密钥。`/api` 始终需要 Bearer 认证。

脚本检查配置和端口，切换 `current` 并重启 `dqx-next.service`。服务以专用用户运行。启动检查要求未鉴权的快照请求返回 401，成功后输出服务状态和版本目录。

国内的服务器直接从 GitHub 和 PyPI 下载可能只有每秒几十 KB。可以在自己电脑上下好 uv 和 Python，核对官方的 SHA-256 再传上去，分别放到 `/usr/local/bin/uv` 和 `/opt/dqx-python/`。依赖可以在运行 `install.sh` 前先从镜像装好，哈希不对会拒绝安装：

```sh
uv export --frozen --no-dev --no-emit-project > req.txt
uv venv --python /opt/dqx-python/cpython-3.12.13-linux-x86_64-gnu/bin/python3.12 .venv
uv pip install --require-hashes --index-url https://mirrors.aliyun.com/pypi/simple/ -r req.txt
```

## 验证与回退

不修改防火墙或现有代理。通过本机 SSH 隧道访问，端口按实际配置调整。

```sh
ssh -o StrictHostKeyChecking=yes -o ExitOnForwardFailure=yes -N \
  -L localhost:18792:localhost:18792 "$host"
```

保持隧道运行，用客户端携带 Bearer 令牌请求快照，提交一条消息并检查事件流里的回复和终态。协议见 [接口契约](../docs/CONTRACT.md)。

若需回退，在目标机恢复匹配的配置和数据，执行 `sudo /opt/dqx-next/releases/<上个提交号>/deploy/install.sh`，再做一次验证。首次安装失败且没有旧版本时运行 `sudo systemctl disable --now dqx-next.service`，保留数据以便排查。

### 用量与追踪

可选 `DQX_DAILY_USD` 按 UTC 自然日限制新 Turn。未设上限时仍记录用量。到达上限后已开始的工作可继续，新的请求会收到 daily_budget。模型费用是用量估算，无法从未返回用量的中断请求推算实际扣费。此类调用会标记 usage_unknown。

`DQX_TASK_USD` 和 `DQX_TASK_REPLIES` 管的是一件活，连它派出去的一起算。用到八成时提醒模型收尾，用完就收走工具，让它交出已有的结果。同一个调用连续六次给出同样结果也会这样停下。以 Codex 作大脑的 bot 走自己的账号，不受这两项限制。

按每百万 token 的美元价格设置 `DQX_INPUT_USD_PER_M`、`DQX_CACHED_USD_PER_M`、`DQX_OUTPUT_USD_PER_M`。默认 0.30、0.006、1.20 取自 [DeepSeek Flash 高峰参考价](https://api-docs.deepseek.com/quick_start/pricing/)。输入含缓存读写，写入按未命中估算。非高峰时段减半，实际账单以提供方为准。

默认不导出追踪。设置 `OTEL_EXPORTER_OTLP_ENDPOINT` 后通过 OTLP HTTP 上报，按 Turn 聚合多次运行、模型调用和工具调用，不上报消息、工具参数或结果。

### 手机和提醒

手机要用 HTTPS 地址打开，扫码登录和系统提醒都靠它。DQX 自己只听本机，前面放一个提供 HTTPS 的入口，两种都行：

- 自己的设备之间用 [Tailscale](https://tailscale.com/kb/1312/serve)：在运行 DQX 的机器上执行 `tailscale serve --bg 8787`，得到一个只有你的设备打得开的 `https://…ts.net` 地址。
- 有域名和服务器的，用 Caddy 之类的反向代理转到 `localhost:8787`。这样全网都能看到登录页，访问令牌一定要保管好。代理不能缓冲 `/api/sessions/*/events`，它是一直开着的事件流。

然后在电脑上用这个 HTTPS 地址打开 DQX，填访问令牌，到「设置 → 设备」点「添加手机或电脑」，用手机相机扫码。iPhone 要先「分享 → 添加到主屏幕」，从主屏幕打开以后才能开提醒。手机上打开「有事叫我」，点「试一下」确认能响。

提醒由谷歌、苹果、微软或 Mozilla 的推送服务转交，服务器要连得上它们。连不上时 DQX 照常工作，只是手机不会响。签名用的密钥在数据目录的 `push-key.pem`，换掉它，所有手机要重新打开提醒。

从 v1.0.0 升级来的数据库，能跟进事项的助手会在第一次启动时自动加上长期目标的两个工具（`plan_set`、`step_done`）。不想要就在「通讯录」里改它能用什么，去掉以后不会再加回来。

### 本地邮件、日历和其他 MCP 服务

用 `DQX_MCP_SERVERS` 传 JSON 数组。示例为本地数据目录，发信只写本地发件箱，不连接个人账号。部署包需要包含 `mcp_servers`。

```json
[
  {"name":"mail","args":["-m","mcp_servers.mail","/var/lib/dqx-next/local"],"replay":{"mail_search":"safe","mail_read":"safe","mail_changes":"safe"}},
  {"name":"calendar","args":["-m","mcp_servers.calendar","/var/lib/dqx-next/local"],"replay":{"calendar_list":"safe"}}
]
```

stdio 可用 command 覆盖当前 Python 解释器，流式 HTTP 改用 url 字段。工具默认 never。query 模式需在 queries 中指定对应的状态查询工具名，入参 execution_id。首次连接记录工具声明的 SHA-256。声明改变后禁用该服务，检查声明后把日志里的新摘要写入该服务的 confirm 字段，重启生效。未列入权限表的已配置工具需要审批，含外部内容时拒绝。

容器执行按需启用。仅在执行账号已具备专用 Docker 环境和 `python:3.12-alpine` 镜像时设置 `DQX_SANDBOX=1`。工作区为唯一读写绑定目录，容器无网络，命令需要审批。真实容器验收单独执行 `DQX_SANDBOX_TEST=1 pytest -q tests/test_sandbox.py`。

工作区需要单独的限额卷，容量至多 64 MiB。启动命令前通过文件系统容量校验，超过上限就拒绝执行。单个文件上限 16 MiB。若由 root 启动，工作区目录交给容器内非特权用户。正式环境使用独立持久卷，验收可用 32 MiB 的临时空卷，把挂载点指定为 `DQX_SANDBOX_TEST_DIR`。验收会创建子目录、实写至配额、清理填充文件并验证下次命令能读到前一次的结果。不要把服务用户加入宿主 Docker 组。

### 接入真实邮箱

先在邮箱开启 IMAP 和 SMTP。只在 `/etc/dqx-next/service.env`（root，0600）设置 `DQX_MAIL_USER`（完整邮箱地址）、`DQX_MAIL_PASSWORD`（授权码）、`DQX_IMAP_HOST`、`DQX_SMTP_HOST`。QQ 可用 `imap.qq.com` 和 `smtp.qq.com`，163 可用 `imap.163.com` 和 `smtp.163.com`。`DQX_IMAP_PORT` 和 `DQX_SMTP_PORT` 默认 993 和 465，均使用 TLS。

MCP SDK 默认过滤子进程的 `DQX_*` 变量。由 [systemd](https://www.freedesktop.org/software/systemd/man/latest/systemd.socket.html) 按连接启动邮箱进程并注入环境，用 `socat` 转接标准输入输出。安装 `socat`，按下列文件名分别写入两个单元。

```ini
# /etc/systemd/system/dqx-next-mail.socket
[Socket]
ListenStream=/run/dqx-next-mail.sock
SocketUser=dqx-next
SocketMode=0600
Accept=yes
[Install]
WantedBy=sockets.target

# /etc/systemd/system/dqx-next-mail@.service
[Service]
User=dqx-next
WorkingDirectory=/opt/dqx-next/current
EnvironmentFile=/etc/dqx-next/service.env
ExecStart=/opt/dqx-next/current/.venv/bin/python -m mcp_servers.imap
StandardInput=socket
StandardOutput=inherit
StandardError=journal
```

执行 `sudo systemctl daemon-reload` 和 `sudo systemctl enable --now dqx-next-mail.socket`。在 `DQX_MCP_SERVERS` 数组中替换原来的 `mail` 项，保留其他服务。

```json
{"name":"mail","command":"/usr/bin/socat","args":["STDIO","UNIX-CONNECT:/run/dqx-next-mail.sock"],"replay":{"mail_search":"safe","mail_read":"safe","mail_changes":"safe"}}
```

重启 dqx-next。若原来已固定本地邮箱的工具摘要，按上文核对新摘要并设置 `confirm`。确认 bot 已启用这四个工具，先搜索、读信、存草稿。草稿和发送均不可自动重放，发信需逐封审批。发送结果不明时，先核实是否已发出。

### 群聊和第二渠道

首次启动时配置 DQX_MAIN_BOT，缺省为 DQX。模型、工具、浏览器域名在 Bot 管理接口维护。定义文件位于数据目录的 bots 下，由事件重新生成。创建群后，在专用应用配置 DQX_FEISHU_SESSION、DQX_FEISHU_CHAT、DQX_FEISHU_OWNER、DQX_FEISHU_APP 和 DQX_FEISHU_SECRET。分别为专用新群会话名、已核验的群 ID、主人在该应用中的 open ID、应用 ID 和应用密钥。使用空的新会话，避免补投历史记录。会话未配置时不连接飞书。

仅在专用应用上订阅 im.message.receive_v1 和 card.action.trigger。启用群消息读取、发送和审批卡片权限。单独在同机受信环境注入应用凭据、DQX_PORT 和客户端 DQX_TOKEN，执行 `uv run deploy/feishu_relay.py`。不要与已有订阅竞争，不要在公开地址暴露回调。发送重试依赖平台按 uuid 去重，超出其保留窗口须由主人核实。

### 每个 bot 的浏览器

镜像在发布目录的 computer 下构建。服务配置添加 DQX_COMPUTER=1 启用。安装脚本以发布号构建镜像，单独安装 dqx-next-computer.service。浏览器通过 Unix 套接字控制，服务账号不能访问 Docker 守护进程。顶层导航的允许列表默认为空，只填写具体的公开主机名，不接受通配符。经审批打开的主机在容器停止前也可访问。页面可以从其他公网主机加载资源和调用接口。

国内服务器从 Alpine 官方源装 Chromium 很慢。运行 `install.sh` 前指定镜像源即可，不指定就用官方源。软件包仍会核对 Alpine 的签名和 `package-lock.json` 里的哈希：

```sh
export APK_MIRROR=https://mirrors.aliyun.com/alpine NPM_REGISTRY=https://registry.npmmirror.com
sudo -E bash deploy/install.sh
```

镜像占约 1.4 GB 硬盘。每个浏览器最多用 700 MB 内存，2 GB 内存的机器一次开一个，多个 bot 同时开浏览器需要更大的内存。不想用时，从服务配置删掉 `DQX_COMPUTER=1` 并重启 dqx-next，再 `systemctl disable --now dqx-next-computer`。

`DQX_MODEL_VISION` 必须与实际模型的图片输入能力匹配。使用纯文本模型时设为 `0` 或不设置，模型的工具列表会隐藏 `browser_screenshot`，主人接管时仍能看画面。只有验证所有使用截图的 bot 的模型都支持图片后，才设为 `1`（`deepseek-flash` 支持）并为相应 bot 启用 `browser_screenshot`。发送截图仍需审批。

首次启用后在 Bot 工具列表中核对 browser_open、browser_read、browser_click、browser_type、browser_select、browser_steps、browser_scroll 和 hand_over。已有定义不会在重启时自动扩权：升级后有新的浏览器工具（如 browser_steps）时，用 `PATCH /api/bots/{name}` 给每个用浏览器的 bot 补上。`tools` 会整份替换，要把原来的工具一起带上。临时容器闲置约五分钟停止，个人资料保留在 /var/lib/dqx-next-computer 的对应目录。回退到未配备浏览器的版本时先停用专用启动器，恢复原服务配置和单元。

容器验收需要 Linux Docker 和独立的测试实例。以 `docker build -t dqx-next-browser:m4-test computer` 构建，再运行 `python -m evals.computer`。L2 浏览器评测使用 dqx-next-browser:current，必须与验收镜像一致。只测试夹具站点，不连接真实求职网站。
