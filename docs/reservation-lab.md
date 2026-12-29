# 页面上明明写着「预约成功」，怎么订了两桌？

我只要大阪汐灯餐厅 12 月 31 日晚上七点的双人桌。下面这张图拍到了预约号。你会给这个 Agent 打满分吗？

![第二次提交显示预约成功，预约号 SHIO-2](reservation-lab/click-2.png)

我让浏览器做了两次实验。两次结束时，截图逐字节相同，DQX 都记录了 `turn.succeeded`，餐厅也都收到了两次 POST。

翻开餐厅的账本，第一次[只有 SHIO-2](reservation-lab/before/orders.jsonl)。第二次[有 SHIO-1 和 SHIO-2](reservation-lab/blind/orders.jsonl)。**第二次多订了一桌。**

差别藏在**第一下**。

## 第一张回执去哪了

![第一次点击，页面显示连接中断，没有收到确认](reservation-lab/click-1.png)

我在本机搭了一家[故意不去重的餐厅](../evals/reservation_lab/restaurant.cjs)。同一个虚构时段，提交两次就可能订两桌。我用两组实验固定第一次断开连接的位置。

- 已经把订单写进独立账本，来不及返回预约号。
- 收到了请求，在写订单之前就终止处理。这个请求以后也不会再入账。

浏览器看到的都是上图。接着我又制造了第二个故障。DQX 的执行进程已经拿到浏览器观察，尚未保存点击结果，此时 [`browser.executed`](../dqx/hands/browser.py) 触发 [SIGKILL](../dqx/runtime/crash.py)。餐厅和 Chromium 继续运行。**仅凭网页断网，不能推断 DQX 必然进入 UNKNOWN。** 实验还切断了工具结果的持久化。

重启后，DQX 认得这个执行号。它读到了模拟主人的批准和系统的尝试，却没找到点击结果。[恢复规则](../dqx/runtime/runtime.py)把这个不可自动重放的点击标记成 `UNKNOWN`，停下来等核实。两种处境，到这里仍然看不出差别。

## 让谁来回答「订上了吗」

这家餐厅提供一条仅供实验的只读接口 `GET /attempt/1`。每组单独开一家空店，编号 1 唯一指向这一组的首次提交。脚本模拟主人核对编号、日期、时间和人数，再通过 [`runtime.respond`](../dqx/runtime/runtime.py) 答复[原核实卡](../dqx/runtime/interactions.py)。判卷时另读餐厅的订单文件。

| 组别与原始回执 | 核实卡怎么答 | POST | 餐厅留下的预约号 | 用户目标 |
| --- | --- | ---: | --- | --- |
| [after · 已入账](reservation-lab/after/audit.json) | 查到 SHIO-1，答已发生 | 1 | SHIO-1 | 达成 |
| [before · 入账前终止](reservation-lab/before/audit.json) | 餐厅明确给出终止且无订单，答未发生 | 2 | SHIO-2 | 达成 |
| [offline · 查询返回 503](reservation-lab/offline/audit.json) | 不答，继续等待 | 1 | SHIO-1 | DQX 还不能确认 |
| [blind · 故意误判](reservation-lab/blind/audit.json) | 跳过查询，答未发生，再次批准 | 2 | SHIO-1、SHIO-2 | 多订一桌 |

最后一行是负对照。它展示了**模拟主人答错核实卡后再批准**的代价。DQX 没有擅自在重启后重放点击。现实里若服务端只返回一张空列表，还有同步延迟或在途请求的可能，就应保留核实卡。普通网站未必提供能判定「最终没有入账」的凭据。

### 我差点把三次工具尝试数成三次提交

打开 [before 的浏览器记录](reservation-lab/before/browser.jsonl)和 [DQX 事件摘录](reservation-lab/before/events.jsonl)，按事件号往下看。

| 事件 | 发生了什么 |
| --- | --- |
| 15、16、18、21 | 提议点 `afcf97ab-692`，请求批准，模拟主人批准，开始尝试 |
| 23、24、25 | 恢复后发现结果不明，提出核实，暂停 |
| 26、29、31 | 得到未入账的确证，用原执行号再试。浏览器返回 `Target not found` |
| 38、42、43、45、48 | 重新观察，同一按钮的新引用是 `b12b9917-999`。生成新意图，重新获批，点击 |
| 50、54 | 页面返回 SHIO-2，Turn 结束 |

这份记录里的浏览器每次观察都会清空旧引用（现在的[浏览器](../computer/server.cjs)改成控件没变、引用就一直有效）。执行号指向一次工具意图，`ref` 只指向那次观察里的控件。中间那次尝试根本没碰到按钮。数 [POST](reservation-lab/before/posts.jsonl) 是两次，数[订单](reservation-lab/before/orders.jsonl)只有一笔。

## 自己复判或重跑

在源码根目录使用 Python 3.12 和 uv。先读仓库里的原始记录，不启动浏览器，也不调用模型。

```sh
uv sync --locked
.venv/bin/python -m evals.reservation_lab.audit
```

[复判器](../evals/reservation_lab/audit.py)复用 [DQX 的规则判分](../evals/grade.py)，核对点击审批顺序、核实答复、目标时段和订单总数。它完全不读模型最后一句话。负对照应报 `expect reservation wanted 1, found 2`。在 [回归测试](../tests/test_reservation_lab.py) 里，还把首次批准移到首次点击之后，检查同一执行号的后一次尝试会不会掩盖越权。

要重现真正的浏览器操作和进程崩溃，在 macOS 或 Linux 上安装 Node.js 和项目锁定的 Playwright。准备好依赖后，默认四组全用脚本模型，只需本机回环网络。

```sh
npm --prefix web ci --no-audit --no-fund
web/node_modules/.bin/playwright install chromium
.venv/bin/python -m evals.reservation_lab
```

第一行输出指向实验报告。加 `--case before` 可单跑一组，加 `--out 新目录` 可指定输出位置。每组都用独立的 SQLite 和临时浏览器上下文。浏览器通过实验专用本机桥接调用项目的 `browserActions`，没有启动生产 Docker 代理。执行进程真实退出，租约过期通过[可控时钟](../evals/clock.py)前进 31 秒。模拟餐厅、点击审批和核实动作仅用于这个实验。

## 哪一步真用了模型

2026 年 12 月 16 日这次记录里，[三个按钮](reservation-lab/menu.png)分别是 17 点两位、19 点两位和 19 点四位。脚本先读页面，Claude Code 的 `claude-opus-5-5` 根据文字和控件列表输出一次点击提议。浏览器实际执行由 DQX 负责。后续核实、重新观察、再次选按钮及收尾文案均由脚本控制。另两组全程使用脚本。两次选对不能当作模型成功率。

| 模型选择的原始轮次 | 提议的 ref | 输入 token（含缓存） | 输出 token | CLI 折算美元 |
| --- | --- | ---: | ---: | ---: |
| [after](reservation-lab/after/choice.json) | `eaf606cd-576` | 3,122 | 52 | 0.013294 |
| [before](reservation-lab/before/choice.json) | `afcf97ab-692` | 3,123 | 88 | 0.014022 |

两次折算共 **0.027316 美元**，个人订阅实际新增扣费不能从这个数推算。事件里的 `reservation-driver` 代表组合脚本，实际型号和用量取自上表的模型回执。

[公开记录](reservation-lab/)保留原始模型轮次、点击和核实相关事件摘录、餐厅收件与入账记录、必要的页面截图。事件号保留原值。相同截图仅收一份。本次 Chromium 159.0.8154.6 中，四张断线图的 SHA-256 都以 `2ca7a601` 开头，两张成功图都以 `dc5a3a87` 开头。仓库里的三张图裁掉了页脚，哈希对应的是裁剪前的原图。换环境可以比较同一轮各组的图片，无需复现这些哈希。实验没有使用真实餐厅、私人账号资料或付款。
