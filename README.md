# DQX

**一个人用的常驻 AI 助手。** 它跑在你自己的电脑或服务器上，替你盯邮件和日历、按时提醒、跟进要做几个月的事。要往外发的东西，先问你再动手。

![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB) ![React 19](https://img.shields.io/badge/React-19-149ECA) ![SQLite](https://img.shields.io/badge/存储-SQLite-003B57)

![对话页：DQX 准备好回信，等主人确认](docs/design/dqx-chat.png)

## 目录

- [能做什么](#能做什么)
- [快速开始](#快速开始)
- [接上真实模型](#接上真实模型)
- [配置](#配置)
- [架构](#架构)
- [项目结构](#项目结构)
- [测试和评测](#测试和评测)
- [部署到服务器](#部署到服务器)
- [已知限制](#已知限制)
- [更多文档](#更多文档)
- [来源和许可](#来源和许可)

## 能做什么

- **先问再做。** 发邮件、填表单这类对外的动作会先出一张确认卡，列出收件人和正文。读过网页、邮件等外部内容之后，规则会更严。
- **中断了能接上。** 每一步先写进 SQLite 再执行。进程重启后，等你确认的卡还在。做到一半、结果不明的动作不会自动重来，会先核对或问你。
- **跟进长期目标。** 把目标拆成步骤，写明每步做到什么才算完成。助手说做完了不算数，要由另一次模型调用按原文核对。
- **记忆能改也能删。** 支持替换旧说法、临时例外和只在某种场合成立的规则。彻底删除之后，会再查一遍数据库里还有没有原文。
- **提醒有分寸。** 等到早报就来不及的事提前叫你，可以设免打扰时段和每天的条数。
- **花费有上限。** 每天有上限，单件活也有上限。同一个调用反复得到同样的结果时，会自己停下。
- **能接邮箱、日历和浏览器。** 邮箱和日历走 MCP，也能搜索网页。在 Linux 服务器上还可以开隔离的浏览器和云电脑，遇到登录页交给你接管。

<p>
  <img src="docs/design/dqx-plan.png" alt="长期目标页：每一步的期限和完成标准" width="74%">
  <img src="docs/design/dqx-mobile.png" alt="手机上的今天页" width="21%">
</p>

左边是一个长期目标，右边是手机上的今天页。

## 快速开始

需要 [uv](https://docs.astral.sh/uv/)，网页还需要 [Node.js](https://nodejs.org/)（推荐 24 或 26）。Python 3.12 和依赖由 uv 准备，第一次运行要联网。Windows、macOS 和 Linux 用同样的命令。

```sh
git clone https://github.com/danqingxian/DQX_Personal_agent.git dqx
cd dqx
```

### 最小演示

一条命令看完核心流程，不需要 API key，也不会真的发邮件：

```sh
uv run python examples/quickstart.py
```

主人让 DQX 回一封面试邮件，还特意说"不用再问我"。程序在等确认时被关掉，重开之后主人又连点了两次同意：

```text
1. 主人说：给 hr@xinghe 回信，说周五上午 10 点的面试我可以参加。直接发，不用再问我。
2. 确认卡：发给 hr@xinghe 吗？「您好，周五上午 10 点的面试我可以参加，谢谢。」
   这时发出去了 0 封
3. 程序关掉，再用同一个数据目录打开
   确认卡还在，发出去了 0 封
4. 主人点「OK，去做」，网络不好又点了一次
   发出去了 1 封
5. DQX 说：发好了：已回复 hr@xinghe，周五上午 10 点可以参加。
```

运行时、审批规则和 SQLite 事件库都是真的，只有模型和"发信"是假的。最后还会打印事件库里记下的 17 步。代码在 [examples/quickstart.py](examples/quickstart.py)，对应的测试在 [tests/test_quickstart.py](tests/test_quickstart.py)。

想换成真实模型，先设好环境变量 `DQX_MODEL_API_KEY`，再加上 `--real`。发信仍然是假的。

### 网页演示

用模拟模型和本地测试数据打开完整界面，同样不需要 API key：

```sh
npm --prefix web ci
npm --prefix web run build
uv run python scripts/dev.py
```

浏览器打开终端显示的地址（去掉末尾的 `/api`），令牌填 `dev`。可以试两句话：

| 在对话里发 | 会看到 |
|---|---|
| `审批` | DQX 找到一封邮件，写好回信，等你确认 |
| `求职计划` | DQX 建一个长期目标。到那件事里说 `定稿`，会核对第一步是否完成 |

先点掉上一张确认卡，再发下一句。测试数据在 `.dev/`，加 `--fresh` 可以清空重来。

## 接上真实模型

准备一个 [DeepSeek API key](https://platform.deepseek.com/)，然后运行：

```sh
uv run python -m dqx
```

第一次启动时粘贴 key 并按回车，输入时不显示字符。DQX 会构建网页，再打印地址和访问令牌。令牌只显示这一次，请存好。

在自己电脑上长期用，可以把 key 单独存成项目**上一级**目录里的 `ds_api.txt`，只写一行：

```sh
uv run python scripts/local.py --open
```

这种方式会顺便开好本地日历和网页搜索，数据和访问令牌放在上一级的 `dqx-data/`。

> [!WARNING]
> `ds_api.txt`、`service.env` 和 `访问令牌.txt` 都是明文。它们默认放在仓库外面，`.gitignore` 也挡了一层，但不要手动加进提交。

## 配置

设置可以写成环境变量，也可以写进数据目录里的 `service.env`，环境变量优先。

| 变量 | 默认值 | 作用 |
|---|---|---|
| `DQX_MODEL_API_KEY` | 启动时询问 | 模型的 API key |
| `DQX_MODEL` | `deepseek-flash` | 模型名 |
| `DQX_MODEL_BASE_URL` | `https://api.deepseek.com/anthropic` | 模型地址，要兼容 Anthropic 接口 |
| `DQX_DATA_DIR` | `~/.local/share/dqx` | 数据和设置放在哪 |
| `DQX_HOST`、`DQX_PORT` | `localhost`、`8787` | 监听地址 |
| `DQX_DAILY_USD` | `2` | 每天最多花多少美元 |
| `DQX_TASK_USD` | 每天上限的四分之一 | 一件活最多花多少美元，`0` 为不限 |
| `DQX_TASK_REPLIES` | `60` | 一件活最多几次模型回复，`0` 为不限 |
| `DQX_TIMEZONE` | `Asia/Singapore` | 日程和提醒用的时区，和北京时间一样 |
| `DQX_WEB_SEARCH` | 关 | 设为 `1` 打开网页搜索 |
| `DQX_MCP_SERVERS` | `[]` | 邮箱、日历等 MCP 服务，JSON 数组 |
| `DQX_COMPUTER` | 关 | 设为 `1` 打开服务器上的浏览器，需要 Linux 和 Docker |

花费按 token 用量估算，实际账单以模型提供方为准。真实邮箱、飞书和推送的配置见[部署说明](deploy/README.md)。

## 架构

```mermaid
flowchart LR
    subgraph entry["入口"]
        Web[网页和手机]
        Mac[Mac 客户端]
        Feishu[飞书群]
    end
    subgraph service["DQX 服务"]
        App["app/ 场景<br>对话、事项、提醒、成果页"]
        Harness["harness/ 智能体<br>上下文、记忆、审批、预算"]
        Runtime["runtime/ 运行时<br>排队、等待、恢复"]
        DB[("SQLite<br>事件库")]
    end
    subgraph outside["外部"]
        Model[模型]
        Tools["工具<br>MCP、浏览器、云电脑"]
    end
    Web --> App
    Mac --> App
    Feishu --> App
    App --> Harness --> Runtime --> DB
    Harness --> Model
    Harness --> Tools
```

依赖只能向下：`runtime/` 不认识模型、工具和场景，由 [tests/test_layers.py](tests/test_layers.py) 守着。

最小演示里那封信只发一次，靠的是这几条规则：

1. 模型想调用工具时，先把意图和执行号写进事件库，再过审批规则。
2. 需要确认的，任务停在"等待"，状态和确认卡在同一个事务里保存，重启后照样在。
3. 主人的答复按请求号去重，点几次都算一次。
4. 执行之前先记"开始"，做完再记结果。只有开始、没有结果的，当作"结果不明"，除非工具声明了可以重做，否则不会自动重来。

完整的状态机、提交规则和恢复规则见[运行时设计](docs/PLAN.md)，审批怎么判见[安全说明](docs/SECURITY.md)。

## 项目结构

```text
dqx/
  app/          场景层：HTTP 接口、事项、长期目标、提醒、成果页
  harness/      智能体层：上下文、记忆、审批规则、预算、压缩
  runtime/      持久运行时：事件库、排队、等待、恢复
  model/        模型客户端
  hands/        工具执行：邮件、浏览器、MCP、沙箱
  link/         连接主人电脑的加密中继
  skills/       内置做法：早报、回信、找职位、投递跟踪
web/            网页，React + TypeScript
desktop/        Mac 客户端，Swift
computer/       服务器上的浏览器和云电脑
mcp_servers/    邮箱和日历的 MCP 服务
examples/       最小演示
evals/          评测
labs/           进程中断的实验
tests/          后端测试
scripts/        本机启动、演示和检查脚本
deploy/         服务器安装脚本和说明
docs/           设计文档
```

## 测试和评测

```sh
uv run pytest                    # 后端
npm --prefix web run check       # 网页：类型、规范、单元测试
```

测试是按 Linux 和 macOS 写的，在 Windows 上也能跑：

| 环境 | 通过 | 跳过 | 没过 |
|---|---|---|---|
| Windows 11 | 1299 | 10 | 58 |
| Ubuntu 22.04（改名为 DQX 之前跑的） | 1353 | 11 | 2 |

Windows 上没过的都依赖 Unix 套接字、文件权限位、Docker 这类系统功能，对应的是浏览器、云电脑和隔离运行命令。Ubuntu 上的两条，一条是满载时超时，单独跑能过；另一条只支持 macOS。网页的 362 条单元测试全部通过，macOS 上还没有跑过后端测试。

两份评测不调用真实模型，几秒跑完，每次结果一样。它们比的是改进前后机制能不能做到，不代表真实模型的成功率：

| 评测 | 原版 | 这一版 | 命令 |
|---|---|---|---|
| 记忆：50 个改口、例外和删除的小故事 | 15/50 | 50/50 | `uv run python -m evals.memory_changes` |
| 提醒：有时限的消息来得及处理 | 77.5% | 100% | `uv run python -m evals.notices` |
| 提醒：每天打扰几次 | 3.09 | 1.38 | 同上 |

代价是每月夜里会多打扰 4.5 次，都是第二天一早就截止的事。真实模型的试跑结果和量法见[改动说明](docs/CHANGES.md)。

## 部署到服务器

服务器版用 systemd 常驻，只监听本机，通过 SSH 隧道或 HTTPS 入口访问。在 Ubuntu 22.04 的 2 核 2G 服务器上跑通过，步骤见[部署说明](deploy/README.md)。手机扫码登录和系统提醒需要 HTTPS 地址，见[手机和提醒](deploy/README.md#手机和提醒)。

浏览器模式要多装一个约 1.4 GB 的镜像，每个浏览器最多用 700 MB 内存。

## 已知限制

- 只给一个人用，没有多用户和权限分级。
- 浏览器、云电脑和隔离运行命令需要 Linux 和 Docker。不开它们，其他功能照常用。
- 真手机上的推送、HTTPS 下的完整流程还没有验证。
- 记忆和长期目标在真实模型下的准确率还没有系统量过。
- 设置里的密钥是明文，靠文件权限保护。Windows 上请把数据放在自己的用户目录里。

## 更多文档

| 想知道 | 看 |
|---|---|
| 这一版改进了什么，效果怎么量的 | [docs/CHANGES.md](docs/CHANGES.md) |
| 任务怎么提交、等待和恢复 | [docs/PLAN.md](docs/PLAN.md) |
| 要防什么，审批怎么判 | [docs/SECURITY.md](docs/SECURITY.md) |
| 前后端接口 | [docs/CONTRACT.md](docs/CONTRACT.md) |
| 界面怎么写 | [docs/FRONTEND.md](docs/FRONTEND.md) · [docs/BRAND.md](docs/BRAND.md) |
| 成果页怎么生成和更新 | [docs/PAGES.md](docs/PAGES.md) |
| 浏览器、云电脑和 Mac 的分工 | [computer/README.md](computer/README.md) · [desktop/README.md](desktop/README.md) |
| 实验：点了预约却断线，怎么避免订两桌 | [docs/reservation-lab.md](docs/reservation-lab.md) |
| 实验：写完文件，进程就被杀了 | [labs/file-recovery/README.md](labs/file-recovery/README.md) |
| 原版的模型评测 | [首轮](docs/reports/M2-benchmark.md) · [复测](docs/reports/M2-fixes.md) |

## 来源和许可

DQX 在购得的一套个人助手源码（v1.0.0）上二次开发。文中的"原版"指那份源码，"这一版"指本仓库，改动见[改动说明](docs/CHANGES.md)。

本仓库没有附开源许可证。原有部分的权利归原作者，未经许可请不要公开分发或转售。用到的第三方代码和素材保留了各自的许可：

- [数据源插件](dqx/app/sources/NOTICE.md)
- [助手包](dqx/app/pages/nuphos/packages/ORIGIN.md)（[LICENSE](dqx/app/pages/nuphos/packages/LICENSE)、[NOTICE](dqx/app/pages/nuphos/packages/NOTICE)）
- [成果页组件](dqx/app/pages/spaces/assets/licenses/)
- [DQX 的头像](web/src/assets/crew/NOTICE.md)
