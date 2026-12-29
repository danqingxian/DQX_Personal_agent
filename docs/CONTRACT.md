# 接口契约

前端、渠道和评测只通过这一份接口接进 DQX。后端照它实现，前端照它调用。接口变更单独提 PR，前后端都以合入后的版本为准。

这一版覆盖 M0 至 M4、网页客户端需要的补充，以及电脑（见第 13 节）。

## 1. 约定

- 基础路径 `/api`。请求和响应都是 JSON，UTF-8。
- 鉴权：请求头 `Authorization: Bearer <token>`。服务端只存 token 的 SHA-256。token 不出现在 URL 里。
- 时间是 Unix 秒，浮点数。
- ID 是不透明的字符串。客户端不解析。
- 写接口都带 `request_id`（AG-UI 用 `runId`），由客户端生成（UUID）。同一 Session 内所有命令共用请求号空间。用同一请求号重试同一命令会得到原回执。更换操作、目标或内容会返回 409。

## 2. 对象

Session 和 Thread 不需要先创建：第一次向某个 Thread 提交时它就存在了。网页客户端固定用 Session `main`、Thread `main`。

```
Turn {
  id:         string
  session:    string
  thread:     string
  request_id: string
  status:     "QUEUED" | "RUNNING" | "WAITING" | "SUCCEEDED" | "FAILED" | "CANCELLED"
  wait:       { kind: string, interaction: string | null, deadline: number | null, on?: string } | null
  runs:       integer      // 已经为它启动过几次执行；恢复一次加一
  error:      { code: string, message: string } | null  // 只在 FAILED 时有值，和 turn.failed 里的一样
  created_at: number
  updated_at: number
}

Message {
  id:      integer         // 提交它的那个事件的 id
  thread:  string
  turn:    string
  at:      number          // 提交的时间（秒）；只在快照里，事件流里看事件自己的 at
  role:    "user" | "assistant"
  content: Block[]
  origin:  "owner" | "timer" | "watch" | "group" | "item" | "delegate" | null
           // role 为 user 且含文字时，这段话是谁说的：主人（提交或插话），或者替主人唤醒 bot 的来源。
           // 工具结果和 assistant 消息为 null
}

Block = { type: "text", text: string }
      | { type: "tool_use", id: string, name: string, input: object }
      | { type: "tool_result", tool_use_id: string, content: string, is_error: boolean }

Interaction {
  id: string
  turn: string
  execution_id: string
  kind: "approval" | "reconcile"
  prompt: { name: string, arguments: object, policy?: "always" | "tainted" }
  deadline: number | null
}

ToolRun {
  execution_id: string
  turn: string
  call_id: string
  name: string
  arguments: object
  replay: "safe" | "query" | "never"
  state: "PENDING" | "AWAITING_APPROVAL" | "RUNNING" | "SUCCEEDED" | "FAILED" | "DENIED" | "UNKNOWN"
  result: { content: string, is_error: boolean } | null
  applied: integer | null  // 交给模型的工具结果消息事件号
}
```

同一轮里已经提出网页访问或浏览器操作（含同批操作，与顺序无关）时，临时读取邮件或日历也要单独批准。在同一线程的下一轮，如果旧网页的返回内容还在对话中，或最近的外部摘要覆盖了这次读取，`mail_search`、`mail_read`、`calendar_list` 仍各自要求批准。已拒绝的访问和明确返回空字符串的历史访问不算。非空错误可能包含网站原文，也要询问。浏览器的主机许可不会授权跨来源检索。

审批卡上的 `deadline` 是答复的最晚时刻，默认在创建后 24 小时到期。新建回信委托、调整委托截止时间、使用带时区的 `deadline` 创建一次性提醒时，若操作时间更早，审批也随之提前到期。恰好到达该时刻即视为超时。新建回信委托还会在读取邮箱前和保存事项时重新核对时间。确认已经收到不代表实际监看已开始。

审批的 `prompt.policy` 说明为什么问主人：`always` 是这个工具每次都要问，`tainted` 是这段上下文读过外部内容，平时不用问的工具这次也要问。界面照它写审批卡的"为什么问你"。

`wait.kind` 为 `signal` 时，turn 没有未完成的工具调用，在等一个外部信号：`on` 是信号名，比如 `computer:<设备 id>`；`deadline` 是最晚等到的时刻；`interaction` 为 null，没有卡可答。`turn.waiting` 事件带同样的数据。叫醒它的只有这个信号，或者截止时间到。等待期间主人发来的消息照旧转成插话（第 4 节），但不叫醒它，醒来以后再交给它；取消立即生效。醒来时先记 `signal.consumed`（kind 为 `wake`），再记 `turn.started`。

`Block` 用的是 Anthropic 消息格式的内容块。工具结果消息用 user 角色。界面按块类型识别，按 execution_id 关联工具进度。

## 3. 事件

所有已提交的变化都是事件。事件只追加，不修改。

```
Event {
  id:      integer         // 全局递增，就是游标
  session: string
  thread:  string
  turn:    string | null
  type:    string
  at:      number
  data:    object
}
```

事件类型如下。

| type | 什么时候 | data |
|---|---|---|
| `turn.queued` | 请求被受理 | `{ request_id }` |
| `message.committed` | 一条完整的消息落盘 | `{ role, content, origin }` |
| `turn.started` | 一次执行开始 | `{ run, epoch, owner, expires }` |
| `turn.succeeded` | Turn 正常结束 | `{}` |
| `turn.failed` | Turn 失败且不再重试 | `{ error: { code, message } }` |
| `turn.waiting` | 暂停执行 | `{ kind, interaction, deadline }`，等信号时另有 `on`，interaction 为 null |
| `turn.cancelled` | 取消已生效 | `{}` |
| `lease.renewed` | 当前执行续租 | `{ epoch, expires }` |
| `run.interrupted` | 执行中断，等待重试 | `{ run }` |
| `tool.requested` | 工具意图落盘 | `{ execution_id, turn, call_id, name, arguments, replay, state }` |
| `tool.started` | 已记录尝试 | `{ execution_id, state }` |
| `tool.result` | 结果落盘 | `{ execution_id, state, result }`。state 为 UNKNOWN 时，result 是告诉模型"可能已经发生，先查再动"的说明 |
| `tool.unknown` | 动作可能已经发生，等主人核实 | `{ execution_id, state }` |
| `interaction.requested` | 审批或核实 | `{ id, execution_id, state, kind, prompt, deadline }`，turn 取外层 |
| `interaction.resolved` | 交互关闭 | `{ id, answer, request_id }` 或 `{ id, expired: true }` 或 `{ id, cancelled: true }` |
| `signal.received` | 插话或取消已受理 | `{ kind, request_id, payload }` |
| `signal.consumed` | 已处理信号 | `{ kind, request_id }`。等信号的 Turn 被叫醒时 kind 为 wake |
| `turn.limited` | 这件活停在自己的上限上，接下来只写收尾回复 | `{ by, cost_usd, limit_usd, replies, limit_replies }`，上限为 null 表示不限。by 为 usd（花费）、replies（模型回复次数）或 repeated（同一个调用反复给出同样结果）。之后照常以 turn.succeeded 或 turn.failed 结束 |

顺序上的保证如下。

- 新建 Turn 时，提交事件和用户消息在同一个事务里写入。
- 每次模型回复可产生一条助手消息。消息与该次的全部工具意图同事务，之后才执行。独立工具可以并行，结果分别落盘，按调用顺序写入一条结果消息。
- 一个 Turn 可多次开始、多次等待，结束时恰有一个终态事件。正常完成时，最后一条助手消息与 turn.succeeded 同事务。回复插话后仍可能继续等待原交互。
- 取消在提交边界生效。已开始的工具仍会记录结果，取消后不再给模型应用这些结果。

客户端收到不认识的 `type` 要忽略，不能报错。

## 4. 写接口

### 提交

```
POST /api/sessions/{session}/threads/{thread}/turns
{ "request_id": "…", "input": "你好" }

201 → { "turn": Turn }      // 新受理
200 → { "turn": Turn }      // 这个 request_id 之前受理过，返回原来的 Turn
200 → { "turn": Turn, "converted": "steer" }  // 队首在等待，给原 Turn 插话，重试也返回该标记
409 → Error
```

返回时请求已经持久受理。转成插话时，响应里 Turn 的 request_id 保留最初的提交号。

### 插话、取消和答复

```
POST /api/turns/{turn}/steer
{ "request_id": "…", "text": "改短些" }

POST /api/turns/{turn}/cancel
{ "request_id": "…" }

POST /api/interactions/{id}/respond
{ "request_id": "…", "answer": { "decision": "approve" } }

200 → { session: string, turn: string, kind: "steer" | "cancel" | "answer", request_id: string }
```

审批选 `approve` 或 `deny`，截止时按拒绝处理。核实选 `happened` 或 `did_not_happen`，可附 `note` 字符串。只有明确选择未发生才允许重试，最多重试一次。取消回执表示已受理，界面以 turn.cancelled 为准。

## 5. 读接口

### 快照

```
GET /api/sessions/{session}/snapshot

200 → {
  "cursor":   integer,     // 这份快照包含到哪个事件为止
  "messages": Message[],   // 按提交顺序
  "turns":    Turn[],      // 排队、运行、等待和失败的 Turn
  "interactions": Interaction[], // 未关闭的交互
  "tool_runs": ToolRun[],  // 未结束 Turn 的所有工具调用，按意图落盘顺序
  "refused":  { "turn": string, "call_id": string, "how": "deny" | "expired" }[]
                           // 主人拒绝或过期没答的调用。Turn 结束后 tool_runs 里没有它们，
                           // 工具结果只有 is_error，客户端靠这一栏把它们和出错分开
}
```

### 事件流

```
GET /api/sessions/{session}/events?after={cursor}
Accept: text/event-stream
```

也可以用请求头 `Last-Event-ID` 代替 `after`；两个都有时以请求头为准。

流里有三种帧：

```
id: 42
event: event
data: {Event}

event: delta
data: { "turn": "…", "run": 1, "seq": 0, "text": "你" }

: ping
```

- `event` 帧是已提交的事件，带 `id`。先补发 `after` 之后的全部，再跟随新的。
- `delta` 帧是模型逐字输出的预览。没有 `id`，不落盘，断线重连后不补发。`seq` 是这一帧在本次模型调用里的序号，每次模型调用从 0 开始。服务端来不及发的帧会丢，客户端靠 `seq` 知道中间缺了。
- 注释行 `: ping` 每 15 秒一次，保持连接。连上后服务端先发一行 `: open`：有些代理要等到第一段正文才把响应头转给客户端，这一行让客户端立刻知道已经连上。

客户端的做法：

1. 取快照，记下 `cursor`。
2. 用 `after=cursor` 订阅。
3. 每收到一个 `event` 帧，更新游标并把事件折进状态。
4. `delta` 只用来显示"正在输入"的文字。看到同一个 Turn 新的 `turn.started` 时清空预览（上一次执行被中断了）；看到它的 `message.committed` 时用完整消息替换预览。`seq` 为 0 时开始新的预览；`seq` 接不上上一帧时，这段预览缺了字，不再显示，等 `message.committed` 或下一个 `seq` 为 0 的帧。重新连上事件流时清空所有预览：断开期间的 `delta` 不会重放，旧预览接不上；服务端崩溃时，旧的那次执行也不会再往下写，下一次执行要等它的租约过期才开始。
5. 断线后用最后的游标重连。

网页端用 `fetch` 读流，因为 `EventSource` 带不了 `Authorization` 头。

## 6. 错误

```
Error { "error": { "code": string, "message": string } }
```

| HTTP | code | 含义 |
|---|---|---|
| 400 | `invalid_request` | 请求体不合格式 |
| 401 | `unauthorized` | 没带 token 或 token 不对，或设备已被断开 |
| 403 | `owner_only` | 这件事只能用访问令牌做，设备凭据不行（第 14 节） |
| 404 | `not_found` | |
| 409 | `request_id_conflict` | `request_id` 已用于不同的内容 |
| 409 | `interaction_already_answered` | 已答复、已过期或已取消的交互 |
| 409 | `turn_closed` | 对终态 Turn 发新的控制命令 |
| 409 | `memory_in_use` | 要彻底删除的记忆正被一轮没结束的回复使用，等它结束再试 |
| 409 | `device_required` | 用访问令牌登录的浏览器没有自己的设备，不能订阅提醒（第 14 节） |
| 503 | `link_unavailable` | 没有配转发服务器，不能配对电脑（第 13 节） |
| 500 | `internal` | |

## 7. 记忆和用量

以下接口沿用第 1 节鉴权和第 6 节错误格式。记忆按 bot 跨会话共享。用量覆盖整个实例。会话事件流只包含发生在该会话的变化。

```
Memory {
  id: string
  bot: string
  kind: "fact" | "preference" | "feedback"
  text: string
  source: { session: string, thread: string, events: [integer, integer], origin: "owner" | "external", ids?: integer[] }
  status: "active" | "superseded" | "deleted"
  supersedes: string | null
  created_at: number
  updated_at: number
  until?: number             // 临时的例外到这一刻失效，长期的那条自己恢复
  applies?: string           // 只在这一种场合成立，比如"工作邮件"
  replaced_by?: string       // 被哪一条替换
}

GET /api/memories
200 → { memories: Memory[] }

PATCH /api/memories/{id}
{ "request_id": "…", "text": "我偏好周五下午" }

DELETE /api/memories/{id}
{ "request_id": "…" }

200 → { memory: Memory }

GET /api/memories/{id}/erase
200 → { memories: string[], messages: Said[], mentions: Said[], files: string[] }

POST /api/memories/{id}/erase
{ "request_id": "…", "also": ["<mentions 里选中的 turn>"] }
200 → { memories: integer, records: integer, left: { tables: string[], files: string[] } }

Said { turn: string, at: number, role: "user" | "assistant", text: string }

GET /api/usage?day=2026-12-12
200 → { day: string, calls: integer, input_tokens: integer, output_tokens: integer,
        cache_read_input_tokens: integer, cache_creation_input_tokens: integer, cost_usd: number,
        limit_usd: number | null }
```

- 列表按插入顺序倒序，只含 active。来源为原会话、线程和事件号闭区间。可用第 5 节事件流按线程和区间查看原文。外部来源始终按引用处理。
- 编辑用非空文本新建一条，保留种类和来源，supersedes 指向被替换的旧记录。DELETE 只是不再使用：返回标记为 deleted 的记录，历史事件保留。要把内容抹掉用 erase，见下一条。未知或已失效的目标返回 404。主人操作记在 main 会话的 main 线程，turn 为空。与该会话的命令共用请求号，重试返回当时的结果，即使记录后来又有变化。
- erase 是彻底删除，只有主人能在设置里做，不提供给模型。GET 先列出会删什么：这条记忆的所有版本（memories）、当初说这件事的对话（messages），以及之后的回复里提到它的地方（mentions，要不要一起删由主人选，放进 also）；files 是工作区里仍含原文的文件，不会替主人删。POST 删掉记忆各版本、对应 Turn 的消息和工具内容、引用它的摘要，再全库查一遍原文，left 是仍找到原文的表和文件，全空才算删干净。换了说法的转述查不出来。备份、模型提供方那边的记录和已经发出去的邮件不在范围内。
- 模型的 remember 可带 replaces（替换哪一条）、until 和 applies。改口时旧的一条标成 superseded 并写上 replaced_by；临时例外和分场合的规则不动原来那条。整理记忆时不会把两条场合不同的合并。
- 本助手整理出的常用偏好最多八条。主人修改其中一条后，下一次生成偏好列表时沿替换关系取同一助手的最新有效主人偏好，包括整理期间提交的修订。删除后不恢复旧版。新建的其他偏好等下次整理再选，按问题检索的结果与这份列表相互独立。
- 会话快照增加 `compactions`，按发生顺序列出 `{id, thread, turn, at, summary, tainted}`：id 是 context.compacted 的事件号，turn 是触发压缩的 Turn，summary 是代替更早对话交给模型的摘要。tainted 为 true 时摘要含外部内容，只作文字显示。
- limit_usd 是每日费用上限，没配置时为 null。
- day 省略时取 UTC 当日，指定时用 YYYY-MM-DD。按事件发生日汇总 model.called，含内部调用。输入已包含缓存读取和写入。费用按调用时配置的单价估算。缺失用量的请求计入次数，未知部分按零累计。

| type | data | 说明 |
|---|---|---|
| `model.called` | `{ model, input_tokens, output_tokens, cache_read_input_tokens, cache_creation_input_tokens, cost_usd, internal?, usage_unknown?, failed? }` | 内部调用、缺失用量或调用失败时相应标志为 true。失败调用也计入已知用量 |
| `context.compaction_failed` | `{ through, stage, reason, attempts }` | stage 为 flush 或 summary，reason 为错误类别，进度两次都没通过检查时为 invalid。当前 Turn 保留未压缩内容，后续 Turn 可重试。连续失败 n 次（n≥2）后，要再结束 2^(n-1) 个 Turn 才重试 |
| `context.recalled` | `{ ids, text, external }` | 本轮首次请求前固定的自动召回和事项上下文。ids 是记忆 ID 列表，text 是实际插入的文字，external 标明是否含外部记忆 |
| `context.compacted` | `{ through, summary, tainted, memory_ids?, state?, quotes? }` | through 为压缩覆盖的最后一个终态事件号，memory_ids 是生成摘要时可能引用的历史召回 ID。state 是模型写的进度，键为 goal、open、decided、facts、done；open、decided、facts 的每一项是 `{ text, ids }`，ids 是所依据的主人消息事件号；done 是字符串列表。quotes 是程序原样带下来的主人原话 `[{ id, text }]`，按时间顺序，过长的只留开头。summary 由 state 生成，供显示。旧事件没有 state 和 quotes |
| `turn.tainted` | `{ reason }` | 可见上下文中有外部内容，记录工具名或来源。Codex 的 bot 每个 Turn 开头记一次，reason 为 `harness` |
| `harness.step` | `{ id, through, deadline }` | Codex 这一步的输入。through 为最后覆盖的消息事件号。整个 Turn 共用同一个截止时刻，见第 13.2 节 |
| `harness.dispatched` | `{ id, device, deadline }` | 步骤在发出前与 step 一起写入，确定设备与授权期限。只代表可能已发出 |
| `harness.accepted` | `{ id }` | 设备明确答复过 running。直接完成的步骤不需要这条事件 |
| `memory.changed` | Memory，可附 execution_id、superseded_by 或 request_id | 每条新增或变更各发一次 |
| `memory.erased` | `{ ids, turns, records, tables }` | 彻底删除完成。只有编号和条数，没有内容。客户端按 turns 丢掉本地留着的消息 |
| `memory.flushed` | `{ through, count }` | 压缩前提取事实 |
| `memory.recalled` | `{ external: boolean, execution_id, ids? }` | 工具检索的记录 ID 和来源。新执行即使未命中也附带空列表，旧记录可能没有 ID |
| `memory.consolidated` | `{ bot, preferences }` | 整理完成，preferences 为偏好 ID 列表 |

读取旧对话时，若其中一次检索包含已删除、替换或找不到的记忆，后续轮次隐藏这整次检索的正文和依赖它的旧摘要。无 ID 的旧版显式检索无法确认状态，同样隐藏。原始聊天、原始事件、本轮已经固定的读取保持不变。超长的 `recall` 仅在对话中提供截断预览，不生成工作区副本。DELETE 不会抹掉用户以前讲过的话、工具参数、既有文件或助手已引用的内容，要抹掉用 erase。例外是压缩带下来的主人原话：被一条已删除的记忆引用过的，之后不再放进请求，state 里引用它的条目也一起去掉，原始事件保留。state 里没标出处的同样内容不受影响。压缩时不从记忆工具返回内容重新提取事实。

压缩提取的记忆可在 source.ids 列出实际引用的事件号，原 events 闭区间仍保留。memory.flushed 可附 turns 数组，标明本次完成提取的 Turn ID，包含提前入队的消息。错误结构不变。turn.failed 的 error.code 还可能为 model_request（不可重试的请求错误）或 tool_truncated（工具参数重试后仍被截断），message 可含脱敏的供应商错误类型和说明。文本截断时在消息末尾明确提示。前端可忽略新增事件，展示错误时按纯文本处理。

## 8. AG-UI

`POST /api/ag-ui` 使用相同的 Bearer 鉴权，接收 AG-UI RunAgentInput，成功返回 `text/event-stream`。每个 data 帧是一个 JSON 事件。threadId 对应 DQX 的 Session，使用其中的 main 线程。runId 是这次提交或答复的请求号，重连用原号、原输入重放本段已提交的输出。换内容复用请求号返回 409。

- 普通请求取 messages 最后一条 user 的非空字符串作为 submit。历史、工具定义和权限以服务端为准。等待时的新提交按第 4 节插话。
- 首帧 RUN_STARTED。文本用 TEXT_MESSAGE_START / CONTENT / END，工具用 TOOL_CALL_START / ARGS / END，结果用 TOOL_CALL_RESULT。预览用 CUSTOM，name 为 dqx.delta，value 为第 5 节的 delta，仅供临时显示。
- 到达等待时以 RUN_FINISHED 结束该段，outcome.type 为 interrupt。interrupts 每次给一个交互，id 为交互号，reason 为 approval 或 reconcile，toolCallId 对应工具调用。metadata 携带 prompt 和 deadline。
- 同一 threadId 换新 runId，以 `"resume":[{"interruptId":"…","status":"resolved","payload":{"decision":"approve"}}]` 恢复。payload 遵循第 4 节 answer。一次只答一张卡，忽略 messages。卡不属于当前会话和线程返回 404。答复沿用原 Turn，从答复处继续，仍有待答复的卡时再次中断。
- 完成或取消时 RUN_FINISHED 的 outcome.type 为 success 或 cancelled，执行失败返回 RUN_ERROR。断开连接不取消 Turn。
- Turn 等信号（第 2 节）时不结束这一段：没有卡可答，流保持打开，Turn 醒来以后接着输出，直到下一张卡或终态。

## 9. 事项与主动通知

```
Item {
  id: string
  session: string
  thread: string
  bot: string
  title: string
  status: "open" | "paused" | "done" | "dropped"
  state: object
  revision: integer
  created_at: number
  updated_at: number
}

GET /api/sessions/{session}/items → { items: Item[] }
GET /api/items/{id} → { item: Item }
PATCH /api/items/{id}
{ "request_id":"…", "expected_revision":1, "title":"投递", "state":{"stage":"已投递"} }

POST /api/items/{id}/pause
POST /api/items/{id}/resume
POST /api/items/{id}/close
{ "request_id":"…", "expected_revision":2 }

POST /api/items/{id}/reschedule
{ "request_id":"…", "expected_revision":2, "deadline":"2026-12-18T15:00:00+08:00" }

POST /api/sessions/{session}/wakes/{id}/stop
{ "request_id":"…", "kind":"timer" }
200 → { "id":"…", "kind":"timer" }

POST /api/notifications/{id}/feedback
{ "request_id":"…", "reaction":"useful" }

GET /api/notifications/rules?session=main
200 → { rules: Rules, timezone: string, sources: { source, title, effect: "now" | "digest" | "drop" }[] }

PATCH /api/notifications/rules
{ "request_id":"…", "rules": { "quiet_start": 22 } }
200 → { rules: Rules }

Rules { quiet_start: 0–23, quiet_end: 0–23, limit: 0–50, lead: 0–720 }
```

- 事项由 item_open 或 track_reply 创建，使用自己的线程。主人可以通过第 4 节在该线程提交和答复。审批卡用 Turn 的 thread 关联事项标题。快照增加 items 和 notifications，分别是当前事项和已投递的通知。客户端按 id 更新。
- 快照还增加 timers 和 watches：status 为 armed 的定时器、status 为 active 的盯梢，只含不属于事项、或所属事项为 open、paused 的。元素分别同 timer.armed 和 watch.added 的 data。事项暂停时它们不唤醒，界面按事项状态显示。
- state 约定用 stage 放当前阶段的短语，界面在事项卡上显示它，其余键值在详情里逐项列出。item_open 和 item_update 的工具说明写明这一点。
- 普通事项的 item_update 和 item_close 都要求提供作决定时读到的 expected_revision。过期或缺失时不修改事项，也不撤销定时器和监看。版本冲突会把当前事项交还给助手重新判断。版本检查只防止提交过期决定，无法验证目标本身是否已经达成。
- 编辑至少提供非空 title 或完整 state 之一。暂停和恢复只在 open、paused 间切换。暂停保留已设的唤醒条件，恢复后补一次。关闭携带 outcome（done 或 dropped），停止后续唤醒。暂停或关闭不撤销已经受理的 Turn。
- 成功返回 200 和 `{item: Item}`。revision 从 1 开始，每次变更加一。旧版本或非法状态变更返回 409 item_conflict。所有写入与所在会话的命令共用请求号，重试返回原回执。
- 主人可反馈 useful、not_useful 或 never。never 针对本类来源生效。成功返回 200 和 `{id, reaction, memory}`，memory 为记忆 ID。超过 24 小时无回应记为 ignored。已记录反馈后换号再答返回 409 feedback_conflict。采纳率为 useful 数除以已投递数。
- Rules 对整个实例生效：quiet_start 到 quiet_end 是免打扰的钟点（相等表示不设），limit 是一天最多几条，lead 是有时限的事至少提前多少分钟。钟点按服务器的 `DQX_TIMEZONE`。sources 是主人的反馈已经改变了去向的来源：最近三十天里同一来源至少三次表态、方向一致才算数，没有表态不算反对。
- 一件事带 act_by（最晚什么时候动手还来得及）时，等到早报就晚了的，不受免打扰、每日上限和以往反馈限制，赶在 act_by 前 lead 分钟投递。已经过期的不再打扰。

| type | data |
|---|---|
| `item.updated` | Item |
| `timer.armed` | `{id, session, thread, item, due_at, schedule, input, status, created_at}` |
| `timer.fired` | `{id, item, due_at, late_by, next_due}`，一次性定时器的 next_due 为空 |
| `timer.cancelled` | `{id, kind:"timer"}`，移除已停止的独立定时器 |
| `watch.added` | `{id, session, item, thread, source, interval, cursor, status, created_at, due}`，source 是 watch_add 的参数，cursor 是内部游标，界面不用 |
| `watch.progress` | `{id, progress, due}`，按 id 覆盖同名字段。邮件检查的 progress 见下文 |
| `watch.ended` | `{id}`，从 watches 移除 |
| `watch.triggered` | `{id, item, marker, summary, urgency, source, act_by?, message_ids?:string[]}`，独立的邮件监看可附这一批命中的邮件编号。只作外部数据 |
| `notify.decided` | `{id, item, summary, urgency, source, decision, reason, context, due?, act_by?}`，decision 为 now、digest 或 drop。due 是打算投递的时刻 |
| `notify.rules` | `Rules`，主人改了提醒规则。在 main 会话 |
| `plan.updated` | `Plan`，见 9.2 |
| `plan.reviewed` | `{id, item, late, missed, ask, next_due}`，一次定期检查的结果。late 是晚了的步骤号，ask 表示要主人拿主意 |
| `notify.delivered` | `{id, item, title, summary, source}`，发往主聊天 |
| `notify.feedback` | `{id, reaction, memory}` |

事项的暂停、关闭和恢复也用于判断下一次唤醒是否有效。投递和反馈发生在同一会话的 main 线程。notifications 元素含投递字段及 reaction，未反馈时为 null。never 对该会话的同一 source 生效。投递时复查，已排队但尚未交付的通知也会被移除，早报排序期间收到的反馈同样生效。静音 digest 会拦下该会话的整份早报。原决定、已送达的记录和底层任务保留。

停止独立安排只针对快照中 `item === null` 的 timers、watches。分别用 kind 为 timer、watch 和不可复用的 id。成功后发 `timer.cancelled` 或 `watch.ended`（可附 kind）。同号重试返回原回执。找不到或不属于本会话返回 404，归属于事项或已经结束返回 409 wake_conflict。停止只影响之后的唤醒，不能撤销已经启动的执行或外部结果。属于事项的安排通过事项控制。

### 9.1 等一封回信

- 主聊天的 `track_reply` 一张审批卡覆盖新邮件检查、截止时间、匹配通知和可选的到期草稿。工具参数为 `title, prompt, deadline`，可选 `mode`（`first` 首封即止，默认值；`each` 逐封通知到期为止）、`weekday`（周一为 1，周日为 7）、`every_s` 及成组的 `draft_to, draft_subject, draft_body`。审批前展示收件人、标题和全文。只有保存草稿的权限。请求审批和文字同意都不代表已生效，以 `item.updated` 和 `watch.added` 为准。
- 该事项的 `state.kind` 是 `reply`，`state.stage` 为中文进度，`state.deadline` 是带时区偏移的 ISO 时间，`state.prompt` 是用户核准的匹配条件，`state.mode` 是停止条件。可改标题、暂停、恢复、关闭。state 由服务维护，不能整体替换。未结束时用 reschedule 改到将来，返回和版本检查同上。应用内审批的 `revise_reply` 也可改期、暂停、恢复或停止。仅 reschedule 接受 deadline 与 weekday。恢复前要延长截止时间时先改期，再按新版本恢复。较早版本的检查结果不能覆盖新决定。
- 邮件监看只检查建立基线后在 INBOX 中可见的新增邮件，按发件人、主题和正文判断。开始前已有、查到前已被移走的邮件和附件内容不在范围内。按 INBOX 新编号识别邮件，移出再移回可能产生新编号。暂停期间不检查，恢复后从原位置继续。快照中的邮件 watch 可含 `progress: {checked:number, matches:number, pending:number, more:boolean, through:number|null, problem:string|null, recent?:{id:string, subject:string, relevant:boolean}[]}`。recent 是最近做出判断的至多五封邮件，主题是来自邮箱的外部文本，relevant 记录模型当时的判断，不能证明没有错分。checked 为已完成判断的累计封数，matches 为符合条件的累计封数。pending 为本页尚未判断和已知需重试的封数，不含未列出的后页。more 表示还有分页或正在补查。through 是最近一次完整检查的取样时间（Unix 秒），不能用当前时间替代。problem 非空时显示检查受阻，不得据此断言没来信。
- first 模式收到第一封匹配邮件便通知并结束。each 模式每封匹配都单独通知，检查持续到截止时的最后一批。第一封匹配就会取消到期草稿，不重复提醒。通知反馈 never 只静音同一来源，不会取消委托。检查范围以首次在截止时间或之后成功取样的上界为准，分页和补查沿用该上界。改到更晚的时间后需要再次取样。检查完成且没有匹配才提醒并按批准的原文执行可选的 `mail_save_draft`。遇到缺口先告知仍待核实，保留检查。委托结束后（含手动停止）`state` 保留 checked、matches、through、recent 和 problem，字段定义与 progress 相同。草稿取决于独立的工具回执，保存进度以最新的 state.stage 为准。原事项线程等待其他答复时，保存任务单独在原 bot 的 child 线程执行，结果仍回到事项。条件草稿在实际调用前（含核实后重试）还要复查当前 bot 的 track_reply 和 mail_save_draft 授权，任何一项已移除都不再发起保存。已交给邮箱的写入无法撤回，结果不明仍走原有核实交互。回信委托的审批和通知只在 Web 会话内处理。track_reply 和 revise_reply 的审批不进群，也不接受群卡片代批。带发件人的短正文（去首尾空白后至多 240 字符）在匹配时直接引用，其余显示摘要。原文和摘要都是外部数据。Web 通知表示已写进会话，不能据此声称设备收到推送或主人已读。

### 9.2 长期目标的计划

```
Plan {
  item: string
  goal: string
  steps: { id: integer, title: string, done_when: string, due: number, status: "open" | "done",
           proof: { from: string, at: string, quote: string } | null }[]
  every: integer    // 几天检查一次
  due: number       // 下次检查
  missed: integer   // 连续几次检查有步骤晚了、又没有新完成的
  rewrites: integer // 上次完成一步以后重排了几次
}
```

- 事项可以带一份计划。快照增加 plans，`GET /api/items/{id}` 有计划时多一个 plan 字段。没有计划的事项照旧。
- 模型用 plan_set 排计划（1 到 12 步，每步写明做到什么才算、什么时候前），用 step_done 报告一步做完。已完成的步骤重排时保留，重排要写原因。连续重排两次还没完成任何一步，只有主人说了才能再改。
- step_done 不采信助手自己的说法。另一次不带工具的模型调用只看主人的话和成功的工具结果，要认定完成，必须给出能在这些材料里逐字找到的一句，存进 proof。找不到就不算。助手要关闭带计划的事项，步骤须全部完成，目标本身也要这样核对一次。主人在界面上关闭不受限制。
- 到了 due 由程序检查：没有步骤快到期或晚了，就只记一条 plan.reviewed，不调用模型；有才唤醒助手。服务停过几次检查只补一次。连续两次没有进展，或已经重排两次，会马上告诉主人。

## 10. Bot、群聊、委派和浏览器

原单聊路径保留。以下写操作沿用第 1 节鉴权和幂等约定。提交成功的配置命令返回 200 和原回执。无效输入返回 400，找不到对象返回 404，重名或仍在使用返回 409。Bot 管理使用独立的全局请求号空间。

```text
Bot = {name, persona, model, tools: string[], memory, hosts: string[],
       harness: "dqx" | "codex", computer: string | null,
       label: string | null, face: string | null}
Thread = {session, id, bot, parent: string|null, kind, created_at}
Group = {session, members: string[], default}
```

- name 使用小写英文字母开头、至多 32 位的字母数字或减号。名称和私有记忆范围 memory 相同。shared 保留。model 是服务配置的模型名或同一接口下可用的模型名。列表只含定义，不含密钥。修改在下一次提交时生效。删除不移除历史记录。
- label 是主人看到的名字，可以是中文，1 到 20 个字；face 是头像，客户端按它选一张内置头像，写法和 name 一样。两项都可省略，默认 null；以前存的定义读出来也补 null，客户端这时自己决定怎么称呼和画它。persona 就是界面上的「说明」，名字下面那一句取它的第一行。
- harness 是谁来想：`dqx` 是 DQX 自己的，`codex` 是主人 Mac 上的 Codex。computer 是第 13 节的设备 id，bot 在那台电脑上动手。两项都可省略，默认 `dqx` 和 null；以前存的定义读出来也补这两个默认值。
- 把 computer 设成或改成一台电脑时，它必须已经配对、没有吊销，否则返回 400。绑定以后电脑才被吊销的，bot 的其他修改照常，它的 Turn 不再拿到这台电脑的工具。harness 为 `codex` 时必须有 computer。Codex 的 bot 由那台 Mac 上的 Codex 来想，只能调 DQX 自己的工具（bot 的 tools 里 DQX 装了的那些），拿不到 Mac 清单里的工具；它的 Turn 一律按看过外部内容判（第 7 节的 `turn.tainted`）。Mac 不在线时 Turn 等着，最多 12 小时。Turn 失败时 `error.code` 可能为 `computer_offline`（Mac 一直没上线）、`codex_failed`（Codex 出错、越权被拒或超时）或 `harness_interrupted`（这一步断在半路，不自动重做）。
- harness 为 `dqx`、绑了电脑的 bot，可用的工具是自己的 tools 加上这台电脑清单上的工具，按 Turn 受理时抄下的那一份算。闸门按 [SECURITY.md](SECURITY.md) 3.1 判：DQX 没有规则的电脑工具，清单写 allow，干净时也要问，读过外部内容以后拒绝。
- hosts 列出浏览器允许顶层导航到的完整主机名。主人批准 browser_open 后，该 bot 也可导航到获批的主机，临时授权随容器停止而失效。重定向和新窗口同样受限。页面可从其他公网主机加载资源或调用接口。所有对外连接仅限公网地址的 80 和 443 端口。
- `GET /api/bots` 返回 `{bots, main, models}`。`models` 是服务器配好了钥匙的模型名，第一个是默认模型；`gpt-` 开头的走 OpenAI，其余走默认接口。创建用 `POST /api/bots`，请求 `{request_id,bot:Bot}`。编辑用 `PATCH /api/bots/{name}`，bot 中只填变更字段。删除用 `DELETE /api/bots/{name}`，请求 `{request_id}`。均返回 `{bot,deleted}`。主 bot 不可删除。
- `GET /api/memories?bot=名称` 读取指定范围，缺省为主 bot。主人通过 `POST /api/memories` 写共享记忆，请求 `{request_id,kind,text}`，返回 `{memory}`。共享记忆管理沿用第 7 节的修改和删除，指定 `?bot=shared`。
- `GET /api/sessions/{session}/threads` 返回 `{threads:Thread[]}`。kind 为 main、member、item 或 child。parent 为父线程 ID。会话快照增加 threads、bots、group（单聊为 null）和 timeline（按事件顺序排列的 group.message 数据）。单聊仍可直接向任意新线程提交，自动绑定主 bot。网页客户端只用 Session main：单聊是 main 线程，群聊是同一 Session 里的 group 和 timeline，两者并存。
- 跟某一位 bot 单聊：`PUT /api/sessions/{session}/threads/{thread}`，请求 `{request_id,bot}`，在说第一句话之前把这个线程绑给它，返回 `{thread:Thread}`。再绑给同一位原样返回；线程已经绑给别人返回 409，bot 不存在返回 404。之后往这个线程提交的 Turn 都由这位 bot 来做。主 bot 的单聊还是 main 线程；网页给其他 bot 用 `dm-<name>`。
- `POST /api/sessions/{session}/group` 创建群，`PUT` 同路径替换成员和默认成员。请求 `{request_id,members,default}`，返回 `{group:Group}`。成员名不可重复，默认成员必须在群中。历史消息保留。
- `POST /api/sessions/{session}/group/messages` 发送 `{request_id,input}`，返回 `{turns:string[]}`。按正文中明确的 @成员 路由，可同时点名多人，未点名交给默认成员。群里只显示公共时间线，成员线程历史和子任务不当作公共消息。机器人转发最多三跳。成员每次收到最近至多 30 条公共消息及本轮内容，不继承以前轮次的私有工具返回。窗口内有其他成员发言或外部材料时，不自动注入私人记忆。其他成员单独触发的回复不能调用工具。主人发起的混合讨论里，原本可直接使用的 `recall`、`read_file`、`mail_search`、`mail_read`、`calendar_list`、`rank_jobs` 也要逐次审批。已写进公共答复的文字仍可见。
- 委派中的父 Turn 可以等待内部回执。interaction.kind 新增 delegation，仅显示进度，主人不答复。子任务审批仍用原 respond 接口，prompt.chain 是从父到子的 bot 名列表。工具状态增加 WAITING，表示工具正等待持久化回执。
- 浏览器读取返回 `text`：页面按阅读顺序一行一项，可操作的控件（包括没有角色、只有点击处理的普通元素）带 `[kfd12]` 这样的编号，字段写出当前值，密码、验证码、卡号和密钥一类字段的值，以及主人接管时在当前页面打的字，不出浏览器，嵌入的其他页面只写一行说明、不读内容。几个控件叫法一样时，行尾的 `(in: …)` 写明各在哪条记录里。编号代表一个控件、它的链接地址、当前状态和读它时所在的记录，不代表某个节点：页面重绘后照样有效，这几样有一样变了，它就拿到新编号，旧编号作废。在表格行、列表项和文章里，记录就是那一项的全部文字，要一字不差（"3 分钟前"这类时间除外）。不在这些里面的，标题、按钮上方最近的金额、外围每一层 1000 字以内的文字里的词都还在，才算同一个，旁边的计数和倒计时变了不算。认出两个都像时也不选，算作找不到。有两种认不出来：页面上没有一个字说明按钮属于谁；只有输入框里的值能说明，比如"姓名 = 张三"下面的"删除用户"。页面自己写出的 `[e1]` 一律改成 `(e1)`。打开和读取返回整页，换了页面时带 `address`（能再次打开的地址；地址里有参数时不给，登录后的参数可能是凭据）。其他动作只返回 `changes`（`+` 新增、`-` 消失），改动超过半页时返回整页。正文超过 64000 字符时 textTruncated 为 true。点击、填写和选择前重新读一遍页面，找不到编号代表的那个控件就不执行，并带回现在的页面。`browser_steps` 按顺序连做最多 20 步点击、填写或选择，每步都做同样的核对，碰到第一处不符或用满约 15 秒就停，最后只读一次页面，返回 `done`（确认做成几步）和 `of`（共几步）。停下的那一步可能已经生效时，`error` 会说明先核对再重做。它只出一张审批卡，`prompt.target` 一步一行，写明控件、所在的记录和要填的值，没读到的明说没读到。页面弹出浏览器自带的确认框时一律答否，`dialog` 是它的原话，`error` 说明这一步没有得到同意。
- handoff 交互的 prompt 包含 reason 和 url。客户端用 Bearer 读取该相对地址 `/api/browser/{id}`，返回 `{image,width,height}`，image 为 PNG 的 base64。接管期间刷新该视图。POST 同地址，发送 `{request_id,action:"click",x,y}`、`{request_id,action:"type",text}` 或 `{request_id,action:"key",key}`，坐标按原图像素。返回 `{accepted:true}`。输入明文经服务转给当前接管的浏览器，不作为输入事件或对话内容保存。交还后页面可见内容可能进入工具回执。一个 DQX 服务进程内，按助手串行执行接管、人工输入、自动读写和核实读取。生成接管卡要等前一项浏览器操作返回。接管卡打开时拒绝自动操作。交还不撤销已发送的请求，恢复读取会等待正在处理的人工输入。主人完成后对该交互 respond，answer 为 `{"decision":"done"}`，模型重新读取页面，并被告知这期间页面上的改动是主人的最新决定，不重做、不撤销。接管结束即关闭入口。浏览器操作结果不明时先读页面，无法判断再由主人核实。

| type | data |
|---|---|
| `bot.changed` | `{bot,deleted}`，管理会话 _bots |
| `turn.queued` | 追加 bot（本次定义快照）和 binding（Thread）。bot 绑了电脑时再追加 computer `{id, tools}`：tools 是受理时这台电脑清单上的工具（第 13 节的 Tool 全文）。电脑已吊销、还没报过清单，或 harness 不是 DQX 时，tools 为空 |
| `thread.bound` | `{thread}`，单聊线程绑给了一位 bot |
| `group.accepted` | `{turns}`，群消息提交回执 |
| `group.updated` | `{group}` |
| `group.message` | `{id,speaker,text,hop,tainted}`，主人的 speaker 为 owner |
| `delegation.started` | `{execution_id,parent,child,to,wait}`，parent、child 为 Turn ID |
| `delegation.delivered` | `{execution_id,parent,child,wait}` |
| `browser.control` | `{accepted:true}`，接管输入的受理回执 |
| `browser.updated` | `{bot,action}`，通知视图刷新，不含页面和输入 |

新增事件和字段只对相应功能生效。飞书使用独立的已配置群绑定，群消息和审批共用以上命令与请求号去重规则。

## 11. 飞书本地适配

- `POST /api/channels/feishu/events` 仅供本机受信的飞书长连接适配器调用，沿用 Bearer，不向公网开放。请求为平台原始 header、event 信封。im.message.receive_v1 使用 message_id 作为请求号，card.action.trigger 使用 event_id。只接收已配置群中主人本人的文本和审批点击。未配置返回 404，发件人或群不符返回 403。
- 群消息映射到绑定的群会话。普通消息返回 200 和 `{turns}`，审批返回 respond 回执。发送渠道不会把同一条群消息作为新的主人输入。
- `channel.delivered` 的数据为 `{id,channel}`，id 是发件箱行号。前端不需要据此重复显示消息。
- 浏览器接管端点暂时不可用时返回 503。输入的回执只表示已受理，重试同一请求号不会重放点击或键入。重新查看画面以确定实际结果。

## 12. 页面

「做成一页」是同一个服务的一部分，网页和 Mac 客户端用同一组接口。鉴权、错误格式、请求号和重试规则同前文。页面事项属于 `pages` 会话。能直接给主人看的中文说明放在 `error.message`。

| 方法与路径 | 用途 |
|---|---|
| GET /api/pages | `{pages, cursor}`，按最近更新排序 |
| POST /api/pages | `{request_id, goal, sources, watch, team?, recipe?, method?, rule?, stamp?}`，返回 `{id}` |
| POST /api/pages/{id} | 一次操作加 `request_id, revision`，返回 `{id}`。旧版本返回 409 |
| GET /api/pages/{id}/history | `{editions}`，新到旧 |
| GET /api/pages/{id}/recipe | 不含用户内容的空白做法 |
| POST /api/pages/{id}/split、/handoff、/postcard、/pick、/append | 导出成文件，或追加到记账等小应用。都只生成文件或写本机记录，不往外发 |
| GET /api/sessions/pages/events?after= | 变化通知，用第 5 节的同一条事件流。收到事件后重读页面列表 |
| GET /api/files | `{files:[{ref, name, digest, updated_at, watched}]}`，主人交来的文件 |
| POST /api/files | `{request_id, name, content}`，content 为 base64，单份至多 1 MiB，返回 `{ref, name, digest, updated_at, watched}` |
| PUT /api/files/{ref} | `{request_id, content}`，存入同一文件的新内容。摘要变化时，跟进它的页面下一次检查就会更新。返回同上 |
| DELETE /api/files/{ref} | 收回文件。引用它的页面保留已整理的内容，之后的读取报错 |
| GET /api/jobs | `{runners:[{id, name, available, hint}], jobs}`。runner 为 `codex` 或 `dsh`，只在后端所在机器装了对应命令行时可用 |
| GET /api/jobs/{id} | 一件工程活的全部：目标、检查方式、步骤、各版改动 |
| POST /api/jobs | `{request_id, name, runner, goal, check, project, example?, zip?}`，zip 为 base64，至多 6 MiB。只存一份副本等主人授权，不执行 |
| POST /api/jobs/{id} | `{request_id, revision, action}`。`run`、`again` 要带 `authorized:true`，在副本里改代码、跑检查。`accept` 只收最新一版，`reject` 留着历史，`stop` 停下。`download` 取已收下那版的 zip，`summary` 取一段不含代码的说明，可以当资料带进任务页 |
| GET /api/computer | `{available, issue, targets}`。浏览器开在后端所在的机器上，要那台机器装了 Chrome 或 Chromium、Node，并在代码目录里跑过 `npm --prefix computer ci`。缺什么，issue 里写明。targets 只有虚构的大阪餐厅样例 `osaka` |
| POST /api/computer | `{action, …}`。`open` 带 `target:"osaka"` 打开样例；`snapshot` 带 `id, revision, source`，把一件任务里的一份资料摊开成离线的只读副本，旧版本返回 409。之后的动作都带 `session, version`：`read`、`next`、`locate`（`query`）、`takeover`、`release`、`click`（`x, y`）、`scroll`（`dy`）、`close`，点和滚只在主人接管时可用，旧画面返回 422。返回一帧 `{session, version, owner, target, title, image, text, note, needsOwner, canNext, source, …}`，资料另有 `first, last, total, pinned`。`extract` 在交还后取回 `{type:"text", name, text}`：标记过的段落，没标记时是画面里完整可见的段落。最多同时开四个，闲置十分钟自动关，重启后全部失效 |
| POST /api/samples、/api/samples/check | 「盯一行」的预览和规则试算 |
| GET/POST /api/methods、/api/methods/suggest | 主人认可的做法 |
| GET/POST /api/kits… | 小队文件的检查、安装、导出 |
| GET /api/templates，POST /api/templates/preview、/install | 助手模板。安装后是第 10 节里的普通 bot |
| GET/POST /api/spaces… | 记账、打卡、旅行手帐的记录 |

- 来源为 `{type:"url", url}`、`{type:"text", name, text}`、`{type:"file", ref}` 或 `{type:"space", instance, name, row?}`。服务端不读取自己磁盘上的用户目录，也不接受路径。
- 页面不再选模型。整理用服务配置的模型，由助手回答时用该 bot 的模型，都计入每日用量和上限。
- team 为 `{lead, helpers, mode, scope?}`，lead 和 helpers 是 bot 目录里的 name，目标和做法全队可见。主笔可读全部任务资料。scope 按帮手列出可读来源的序号（从 0 起），创建时解析为资料 ID。未指定的帮手没有资料权限，之后新增的附件不继承权限。已有任务沿用保存的分配。定期整理用页面操作 `cadence` 设置。模板自带的日程只在预览和安装的返回里列出，不自动生效。助手的偏好就是它的记忆，用 `/api/memories?bot=` 读写。
- `unread` 表示 DQX 写出了主人还没打开看的一版，页面操作 `seen` 把它清掉。`changes` 是最近一版带来的变化。主人自己动的那一行不算，只列它带动的别处。
- 页面更新走通用发件箱，在 `pages` 会话里发 `notify.delivered`，item 为页面 id。title 和 summary 只写固定文案，不含项目名、来源和正文。Mac 客户端据此弹通知。
- 页面的每次工具调用都经过同一个闸门。整理过程只能读主人选定的资料、保存这一页，不能发信、操作浏览器或写其他记忆。

## 13. 电脑

主人的电脑经加密链路连回 DQX（见[电脑与工具](../computer/README.md)）。DQX 和电脑都只往外连同一台转发服务器，DQX 由 `DQX_LINK_RELAY` 指定，没配时不能配对。鉴权、错误格式和请求号规则同前文。

```text
Computer = {id, name, online: boolean, paired_at: number, tools: string[],
            runners: {id, available: boolean, hint}[]}
```

| 方法与路径 | 用途 |
|---|---|
| GET /api/computers | `{computers: Computer[]}`，不含已吊销的 |
| POST /api/computers/pairing | `{request_id}`，返回 `{uri, expires_at}`。没配转发服务器返回 503 `link_unavailable` |
| DELETE /api/computers/{id} | `{request_id}`，返回 `{computer, revoked: true}`，computer 是设备 id |

- id 是设备 id，`d-` 开头，由电脑的公钥算出。name 是配对时电脑报的名字。online 表示连着，并且这次连上以后报过清单。tools 和 runners 来自最近一份清单。
- 配对：每次请求开一个新的一次性配对码，旧码随即作废。码 600 秒内有效，只能用一次，输错 5 次作废，只存在内存里，不进事件，所以同一请求号重试也拿到新码，DQX 重启后旧码作废。uri 形如 `dqx://pair?v=1&server=…&host=…&key=…&code=…&name=…`，server 取 `DQX_LINK_PUBLIC`，没配时同 `DQX_LINK_RELAY`。主人把它粘到 Mac 菜单栏的「配对这台电脑…」。
- 吊销：按请求号去重，记在 `_computers` 会话。这台电脑的密钥作废，连着的链路马上断开，再连时被拒绝；它要重新配对，只能换一把新密钥。找不到或已吊销返回 404。电脑也可以自己吊销（Mac 菜单栏的「断开这台电脑」），事件里 by 为 computer。

| type | data |
|---|---|
| `computer.paired` | `{id, key, name}`，key 是电脑公钥的 base64url |
| `computer.manifest` | `{id, manifest}`，清单变了才记 |
| `computer.revoked` | `{id, by}`，by 为 owner 或 computer |

这三种事件在 `_computers` 会话，thread 是设备 id。

### 13.1 清单

电脑每次连上，先报一份清单，说明它能做什么、每样怎么判：

```text
Manifest = {v: 1, name, tools: Tool[], runners: {id, available: boolean, hint}[]}
Tool = {name, description, input_schema: object,
        replay: "safe" | "query" | "never",
        rule: {clean: Action, tainted: Action, outward: boolean, reads_external: boolean}}
Action = "allow" | "ask" | "deny"
```

- 键必须正好是上面这些。name 1 到 64 字；工具至多 32 个，runners 至多 8 个，整份 JSON 至多 64 KiB。
- 工具名是小写字母开头的小写字母、数字和下划线，至多 64 位，不能重复，也不能和 DQX 自己的工具同名。description 1 到 1024 字。input_schema 是 type 为 object 的 JSON Schema。
- replay 说明调用断在半路以后能不能再问：safe 按同一编号再问，query 只查结果，never 记成结果不明，由主人核实。rule 是闸门的四栏，含义同 [SECURITY.md](SECURITY.md) 第 2 节，生效的取 DQX 的规则和清单里更严的那个。
- 不合格的清单会被拒绝（链路上回 `INVALID_MANIFEST`，附原因），这台电脑不算在线。

### 13.2 链路上的调用

链路里的调用只在 DQX 和电脑之间，前端用不到。写在这里，是因为 Mac 上的电脑程序照它实现。

电脑调 DQX：

| 方法 | 参数 | 说明 |
|---|---|---|
| `computer.hello` | `{manifest}` | 每次连上后的第一个调用。报过以后才算在线 |
| `work.done` | `{id}` | 一件活做完了。只是提示，可能丢 |
| `work.progress` | `{id, text}` | 进度，text 至多 400 字。只是提示，可能丢 |
| `computer.revoke` | `{}` | 电脑自己断开。DQX 先回答，再断开链路 |

都返回 `{}`。别的方法回 `UNKNOWN_METHOD`；没配对或已吊销的电脑，任何调用都回 `NOT_PAIRED`。

DQX 调电脑：

| 方法 | 参数 | 返回 |
|---|---|---|
| `work.start` | `{id, kind, params, wait}` | Work。活还在做时，最多等 wait 秒再回答 |
| `work.get` | `{id}` | Work，没见过这个 id 时 state 为 missing |
| `work.cancel` | `{id, kind?: "codex"}` | 一般工作查无此号时回 missing。Codex 停止请求指定 kind，先于开工到达时保存 stopped，同号工作迟到也不再启动 |

```text
Work = {state: "running" | "done" | "stopped" | "lost" | "missing", result?: object}
```

- 同一个 id、同样的 params 再问，电脑交回它记下的状态和结果，不另做一次；同一个 id 换了 params，回 `CONFLICT`。
- 工具调用：kind 为 `tool`，id 是工具调用的 execution_id，params 是 `{name, arguments}`，wait 为 60，做完的 result 是 `{content, is_error}`。
- 电脑不在线时，工具调用马上失败，结果写「Mac 不在线」，什么都不发。发出去以后没拿到结果（链路断了、活丢了，或 60 秒还没做完），按工具的 replay 恢复：safe 按同一 id 再问，query 用 work.get 查，never 记成结果不明。
- Codex 的一步：kind 为 `codex`，id 是 `<turn id>:<through>`，与第 7 节 `harness.step` 的 id 相同，wait 为 30。params 是 `{key, turn, bot, persona, messages: string[], results: {id, name, content, is_error}[], tools: {name, description, input_schema}[]}`：key 认 Codex 的会话（通常按 bot、会话、线程区分，含分隔符或过长时编码；群聊按 bot 和本次 Turn 区分），messages 是这一步新到的消息，results 是 Codex 上一步要的 DQX 工具的结果，tools 是这一步 Codex 能调的 DQX 工具。做完的 result 是下面三种之一：
  - `{kind: "tool", id, name, arguments, text?}`：Codex 要调一个 DQX 工具。id 是 Codex 那边的调用号，DQX 用它作工具调用的 call_id；Mac 把这次调用一直开着，等下一步带来结果。
  - `{kind: "final", text}`：Codex 答完了。
  - `{kind: "error", message}`：Codex 出错，或想做超出权限的事被拒。
- Codex 的每个 Turn 自受理起共用 12 小时。离线时先等设备，派发前在一笔事务里检查插话，有新消息就重新计算输入，否则固定步骤与目标。固定后收到的新消息不能修改同号步骤。过期或撤销设备会阻止后续派发和使用迟到的回答，不会撤销外部已发生的操作。由这一授权发起的待批操作也受期限和撤销限制。
- 步骤可能已发出时先用 work.get 查询。运行中等待设备通知，在线时最迟 60 秒复查一次，且不超过截止时刻。只有从未收到 running、设备明确查无此号时，才可用同一编号和输入再次请求。明确接单后记录消失则停止并提示核实。
- 电脑程序重启时，未完成的 Codex 步骤记成 lost，DQX 不会自动重做。Mac 上没装 codex-acp 时回 `UNAVAILABLE`，message 写怎么装。DQX 等 Mac 上线或等它做完时，按同一 id 再问。收到取消或记录这一轮失败时，DQX 把最近一次派发的 `work.cancel` 放进发件箱。已配对的设备重连后会补发，暂时忙时会重试。Mac 按步骤编号和原轮次停止仍在运行的工作，包括已经给出工具请求、还在等待结果的提示。停止不会撤回已经发生的操作，设备离线时不能保证立即停止。Mac 收到另一个 Turn 的一步时，也会先取消上一个 Turn 还没答完的那一步。
- 清单的 runners 里，`codex` 说明这台 Mac 装没装 codex-acp：available 为 false 时，hint 写怎么装。

## 14. 主人的设备

手机和别的浏览器各有一份自己的凭据，可以单独断开。访问令牌留在主人自己的浏览器里。

```
GET /api/devices
200 → { devices: Device[], current: string | null, push_key: string | null }

POST /api/devices/code
200 → { code: string, expires_at: number }

POST /api/devices/claim          // 不带 Authorization，码就是凭据
{ "code": "…", "name": "我的手机" }
200 → { token: string, device: { id, name, created_at } }   // token 只返回这一次

DELETE /api/devices/{id}
200 → { revoked: string }

PUT    /api/devices/push  { "endpoint": "https://…" }  → { push: true }
POST   /api/devices/push                               → { sent: boolean }   // 试一下
DELETE /api/devices/push                               → { push: false }

Device { id, name, created_at, seen_at, push: boolean, current: boolean }
```

- 配对链接是 `<地址>/#pair=<码>`。码写在 `#` 后面，不会进服务器日志。它十分钟后作废，用一次就失效，连错五次也作废。同时只有一个码有效。
- 设备凭据和访问令牌一样放进 Authorization。它能做主人平时做的一切，除了再加一台设备和配对电脑（403 owner_only），也只能断开自己。服务器只存凭据的摘要，最多二十台。
- 断开立即生效，已经打开的事件流也会结束。
- current 是这个请求所用的设备，用访问令牌时为 null。push_key 是推送公钥，没开推送时为 null。
- 推送是标准的 Web Push，不带任何内容，浏览器收到后只显示一句固定的话，点开再从 DQX 读。订阅地址只接受谷歌、Mozilla、苹果和微软的推送域名。确认卡三十秒没人答才推，已经答了就不推。推送服务说订阅失效时自动退订。
- 设备的变化记在 `_devices` 会话：`device.added {id, name, created_at}`、`device.revoked {id, name}`。
