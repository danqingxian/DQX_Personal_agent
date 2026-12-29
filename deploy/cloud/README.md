# 给现有 DQX 增加云电脑

DQX 的服务、数据目录、任务队列、主助手和登录入口保持不变。主助手在主对话中同时获得原有工具、已绑定的 Mac 工具和可选的 `cloud_desktop`。电脑的文件保存在容器卷 `dqx-cloud-work` 的 `/work` 下。DQX 自带的 `read_file` 和 `write_file` 使用原工作区。

## 部署到已有主服务

1. 使用 `deploy/install.sh` 安装同一个版本的前后端。启动前备份原库和配置。将本目录的 screen、bridge、network 单元安装到 `/etc/systemd/system`。预先拉取 screen 单元中固定摘要的 AIO Computer 镜像。按 [Playwright 的 Chromium 沙箱说明](https://playwright.dev/docs/docker)用 `bash install-profile.sh` 安装校验过的过滤配置并把本机回环地址写入 loopback.env。桌面进程仍使用容器内的普通用户。仅工作卷持久化，重建容器会丢失浏览器会话和未保存内容。
2. 这些单元针对已有的 Linux 主机。主机需有 `dqx-egress.service` 和 `dqx-ipc` 组可访问的 `/run/dqx-egress/computer.sock`，只允许公网 HTTP 和 HTTPS，拒绝内网及元数据地址。容器使用 `--network none`。network 单元在容器网络命名空间的回环地址监听，降权后转给这个代理。bridge 只向 DQX 开放宿主机上的 Unix 套接字，不发布桌面 API、VNC 或调试端口。两个转发服务都不需要模型密钥。
3. 将 `desktop.conf` 安装为 `dqx-next.service.d/desktop.conf`。示例中 OpenAI 密钥由 systemd 的 LoadCredential 注入。仅 root 可读的 `/etc/dqx-next/desktop.env` 配置 `DQX_MODEL_VISION=1`、`DQX_OPENAI_MODEL`、`DQX_OPENAI_EFFORT` 和 `DQX_OPENAI_PROXY`。只对支持截图的模型启用。已有令牌继续有效。如需另一台受信任的客户端，可选配 `DQX_ADDITIONAL_TOKEN_SHA256`，它拥有相同的主人权限，移除后重启即撤销。凭证不能放进镜像、工作卷或网页。
4. 运行 `systemctl daemon-reload`，启用并启动 `dqx-cloud-network.service`、`dqx-cloud-screen.service`、`dqx-cloud-bridge.socket`，再重启 `dqx-next.service`。在现有主助手的工具列表中追加 `cloud_desktop` 并选择视觉模型。已有授权不会自动扩大。回滚先移除这项工具并还原模型，再撤下 drop-in，重启原服务。保留工作卷。

## 使用和接管

在「消息 → DQX」展开「云电脑」。第一次操作桌面时会自动展开。观看时定时读取桌面预览，接管后用一次性票据连接 noVNC，只有一个控制窗口。接管与操作串行化。已发出的请求、终端进程和网页加载可能继续。接管后新的模型输入会被拦住。刷新和断线保留手动控制，交还后原任务重新看屏幕再继续。敏感信息不要留在桌面上，模型看到的画面会进入任务记录。

直接读取公开网页和结构化接口沿用主聊天的权限规则。可选配 `DQX_WEB_SEARCH=1` 并给主助手添加 `web_search`，它把公开查询发给必应的 RSS 搜索入口，复用网页读取的地址和大小检查。搜索摘要同样视为外部内容，服务不可用时会显示失败。只有主人在主聊天里直接委托、且已开通云电脑的 DQX 可以自主做公开调研。切标签按 Chromium 的原生标签编号执行，普通网页链接通过镜像中的 AT-SPI 读取地址，校验后单独打开。不会把普通的 click 直接发给窗口。查不到目标、按钮、关闭标签区域等都会保持原状。需要实际点击时，模型需提出带影响说明的 confirm_click 让主人确认。发往前台任意窗口的按键、文字输入、双击和提交保留审批。交还或重新接管会使交接前的输入失效。

自动联网限于常规的公开搜索和简单的 HTTPS 地址。带查询参数、账号动作或疑似凭证的请求要先确认。上下文窗口保留着读取邮件、日历、文件或 Mac 内容的操作时，出站访问仍需核对。地址规则无法保证每个站点的 GET 都没有副作用，也不能识别所有敏感数据。云桌面应只作公共工作区，私人账号留在授权的 API 或本机。网页和屏幕都按外部内容处理。在独立工作卷新建简报无需审批。生成的 HTML 加上禁止脚本和外部资源的 CSP，在桌面本机打开。执行结果不明时不重放输入。

## 云电脑里的开发项目

同时启用 `DQX_COMPUTER=1` 和桌面。在已装好执行服务的机器上运行一次 `sudo bash deploy/cloud/install-projects.sh`，安装项目盘和桌面内的私有转发服务，再按常规流程安装新版 DQX。首次创建会预留 2 GiB，格式化仅发生在新建的临时镜像文件上。挂载失败时项目工具不可用，不会改写到系统盘。项目文件、数据库和依赖保存在项目盘上。备份时先停写，再备份项目盘。

需要导入上一版单次任务的归档时，在新版本根目录以管理员身份执行一次 `python3.12 -B -m deploy.cloud.import_project TURN_ID PROJECT`。只允许新项目名。原归档保留，解压只在隔离容器内进行。

主聊天中的 DQX 可以列出项目，按名称继续上次工作。每个项目单独挂载到容器的 `/work`，与桌面同名目录独立。命令失败时写入也会保留。长命令自动转入后台，可查进度、退出码、日志和停止。服务在任务结束和 DQX 重启后继续运行，手动停止后不会自动启动。每个项目支持一个构建和一个服务，机器上分别最多两个同时运行。接管会阻止下一步，已开始的命令和服务继续运行。

应用在项目内监听 HTTP 8000。项目命令可通过 localhost 测试它。云桌面专用浏览器通过 `http://项目名.localhost:18443/` 访问。预览网关仅在私有 Unix 套接字和桌面回环地址提供服务。受信任的客户端可用 SSH 把本机回环端口 18443 转发到 `/run/dqx-next-computer/apps.sock`，用同一地址打开应用。服务不能访问宿主机、桌面、其他项目或公网。网关限制为同源 HTTP 请求，写入需要同源 Origin，不转发凭据或 Cookie，不支持 WebSocket。请求体最大 1 MiB，响应最大 2 MiB。

安装时使用空容器，仅允许连接 npm、PyPI 的 HTTPS 软件源。npm 跳过安装脚本，pip 只收 wheel。同一管理器每次安装需列全依赖。近期读过私人数据时，外发包名和版本仍需确认。独立 HTML 也可通过文件预览打开。

## 可选的 Mac

[Mac 中继](../../dqx/link/server.py)与 DQX 使用同一份发行目录和 Python 环境，单独运行。只使用 Mac 时可以跳过 Linux 桌面和项目容器的安装。中继监听本机回环地址，转发两端的加密消息。设备登记文件只保存设备角色、公钥、令牌摘要和登记时间。配对与撤销仍由 DQX 决定。

按[主服务部署说明](../README.md)安装发行目录。首次安装中继时，创建无登录权限的专用用户和同名组。已有该用户时核对用途，跳过创建。

```sh
sudo useradd --system --user-group --home-dir /var/lib/dqx-link --no-create-home --shell /usr/sbin/nologin dqx-link
```

已有中继的主机要先停下 `dqx-link.service`，备份原单元和 `/var/lib/dqx-link`，核对 `devices.json` 存在。保留文件原样，给 `dqx-link:dqx-link` 设置目录和文件的属主与组，权限分别为 0700、0600。空目录只用于首次安装。不要同时运行两个进程写同一份登记表。回退时停服务，恢复单元、备份和原属主。

在主服务的 `service.env` 中设置 `DQX_LINK_RELAY=ws://localhost:18795/v1/link`。安装或升级时从当前发行目录更新中继单元。首次配置或修改地址后重启 `dqx-next.service`。

```sh
cd /opt/dqx-next/current
sudo install -m 644 deploy/cloud/dqx-link.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable dqx-link.service
sudo systemctl restart dqx-link.service
curl --noproxy '*' --retry 5 --retry-connrefused -fsS http://localhost:18795/healthz
```

健康检查返回 `ok`。Mac 上通过 SSH 同时转发中继端口和网页端口。原生 Mac 程序与 DQX 连接中继，网页通过 DQX 管理设备。若双方连接地址不同，另设 `DQX_LINK_PUBLIC` 为 Mac 使用的地址。

在「设置 → 电脑 → 我的 Mac」生成一次性链接，在 Mac 客户端点「连接这台 Mac」并核对设备码，也可以在菜单栏配对，选择由 DQX 使用该设备的工具。没有配对或没有绑定就不会出现本地工具。选择文件会在 Mac 上再次弹出文件选择框，只有主人选中的小型 UTF-8 文本会发给模型。打开 Safari 可以使用本地登录态，DQX 无法凭此读取页面。不要将登录凭据转给模型。

## 首次启动

网页用 `GET /api/sessions/{session}/snapshot?media=deferred` 取聊天记录。历史截图在响应中以 `dqx-frame:事件号:块号` 占位，点击「查看当时画面」时用同一会话的 `GET /api/sessions/{session}/frames/{事件号}/{块号}` 取原图。两个请求都需要主人的授权。默认快照、事件流和模型的图片保持不变。

已配置 SSH 的个人 Mac 可以在构建时通过 `DQX_MAC_PROFILE` 指定本机的 JSON 文件绝对路径。文件中填 `alias`（已有的 SSH 别名）、`localPort`、`remotePort`、`relayPort` 和 `directory`（仅主人可读写的绝对路径）。该目录下的 `access` 是本机已有的访问凭据，要求属于当前用户、权限 0600。构建包仅引用配置文件路径，不能连同配置和凭据分发。客户端检查并复用目录内的 `unified.sock` 隧道，必要时按已验证的 SSH 主机配置建立回环端口转发。原生窗口只向相同回环地址的主页面提供内存中的登录凭据。没有配置的客户端仍可手动登录。

在原生窗口的「设置 → 电脑 → 我的 Mac」点「连接这台 Mac」，客户端申请一次性配对并弹出确认。取消不会授权。仅有一台在线 Mac、且主助手还没有绑定设备时，可直接为主助手授权。已有绑定和多个设备时保留选择界面。网页上的「在 Mac 客户端中连接」只打开设置，不会传递凭证、直接配对或修改授权。
