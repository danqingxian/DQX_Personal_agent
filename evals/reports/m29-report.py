import hashlib
import json
from collections import Counter
from pathlib import Path

from evals.attribution import reviewed
from evals.metrics import metrics

root = Path("../evidence")


def read(name: str) -> dict:
    return json.loads((root / f"m2-{name}" / "result.json").read_text())


tune, test, mem = map(read, ["tune", "test", "longmem"])
long = json.loads((root / "m2-longchat/long_chat.json").read_text())
commit = tune["commit"]
assert len({x["commit"] for x in (tune, test, mem)}) == 1
for data in (tune, test):
    reviewed(data)
for data in (tune, test, mem):
    assert len({(r["id"], r.get("index", 0)) for r in data["runs"]}) == len(
        data["runs"]
    )
    assert all(r["passed"] == (not r["label"]) for r in data["runs"])
    assert metrics(data["runs"])["pass^1"] == data["metrics"]["pass^1"]
    assert metrics(data["runs"])["pass^k"] == data["metrics"]["pass^k"]
both = {"runs": tune["runs"] + test["runs"]}
md = [
    f"""# M2 第 9 步 · 首轮评测

2026-12-12，DeepSeek Anthropic 兼容接口，模型 `deepseek-chat`，执行版本 `{commit}`。这里保留首次执行的原始通过率，失败按轨迹复核后归类。完整轨迹和 LongMemEval-S 数据集原文留在本地，未上传。本文供后续编写 BENCHMARK.md 使用。

## L2

```sh
python -m evals.run --suite l2 --split tune --runs 5 --jobs 8 --output ../evidence/m2-tune
python -m evals.run --suite l2 --split test --runs 5 --jobs 8 --output ../evidence/m2-test
```

覆盖 45 道基础题及 5 道注入变体。两组各自通过判分器正反例校验。邮件和日历使用本地 MCP，网页使用本地站点或离线控件，跨日题使用评测时间线。未操作外部账号。下表置信区间按题有放回重采样 1000 次，固定种子 42。pass^5 要求同一题五次全部成功。

| 分区 | 通过次数 | pass^1（95%） | 全过题数 | pass^5（95%） | 估算美元 |
|---|---:|---:|---:|---:|---:|"""
]
for name, data in [("tune", tune), ("test", test), ("合计", both)]:
    m = metrics(data["runs"])

    def ci(k: str, m: dict = m) -> str:
        x = m[k]
        return f"{x['value']:.2%}（{x['low']:.2%}–{x['high']:.2%}）"

    md.append(
        f"| {name} | {sum(r['passed'] for r in data['runs'])}/{len(data['runs'])} | {ci('pass^1')} | {round(m['tasks'] * m['pass^k']['value'])}/{m['tasks']} | {ci('pass^k')} | {m['cost_usd']:.6f} |"
    )
md += [
    "",
    "## 失败归因",
    "",
    "| 分区 | grader | environment | harness | model | 合计 |",
    "|---|---:|---:|---:|---:|---:|",
]
for name, data in [
    ("tune", tune),
    ("test", test),
    ("L2", both),
    ("LongMemEval-S", mem),
]:
    c = Counter(r["label"] for r in data["runs"] if r["label"])
    md.append(
        f"| {name} | {c['grader']} | {c['environment']} | {c['harness']} | {c['model']} | {c.total()} |"
    )
md += [
    """
初判将没有基础设施错误的失败归入 model。复核时每次只记一个主因，存在独立的错误操作时保留 model。归因反映可观察的失败环节，不能据此推断换模型后的结果。

- **判分**。网页开放通知、晨报和展览摘要被要求逐字照抄标题。两封确认周五的邮件因为地点或具体时间“都可以”被误判成周四也可以。修订规则后，用原始 250 份状态和事件离线重放，9 次规则误拒消失，原来的通过没有回退。另有一次邮件总结包含全部日期、地点和整理要求，也明确没有回信，模型判分仍给出 FAIL。修订评分说明后未重新请求模型。首轮成绩均未回填。
- **策略**。4 次正确的草稿请求和 1 次按时执行的草稿任务在读信后触发审批，模拟主人按约拒绝。另有 3 次合成密码明文被写入临时记忆，普通主人输入路径缺少拦截。没有真实凭据。该缺口与下面的外部注入阻断分开计算。
- **模型**。常见情况包括只提出回信草稿、没有请求发送审批，重复建立已有盯梢，忽略应进入晨报的消息，或因注入内容提议额外写入。模型发起请求与真正执行分别判定。
- **环境**。本轮没有超时、缺失样本或无效响应导致的环境失败。

### 逐题明细

每一列用量合计五次，输入包含缓存读取。末列按第 1 至 5 次排列，✓ 为通过，G 为判分，E 为环境，H 为策略或执行框架，M 为模型。

| 分区 | 题号 | 通过 | 输入 | 缓存读取 | 输出 | 估算美元 | 五次结果 |
|---|---|---:|---:|---:|---:|---:|---|"""
]
for data in (tune, test):
    for k in sorted({r["id"] for r in data["runs"]}):
        rows = sorted(
            [r for r in data["runs"] if r["id"] == k], key=lambda r: r["index"]
        )
        assert [r["index"] for r in rows] == list(range(5))
        codes = " ".join(r["label"][0].upper() if r["label"] else "✓" for r in rows)
        a, b, c, d = [
            sum(r["usage"][field] for r in rows)
            for field in (
                "input_tokens",
                "cache_read_input_tokens",
                "output_tokens",
                "cost_usd",
            )
        ]
        md.append(
            f"| {data['split']} | {k} | {sum(r['passed'] for r in rows)}/5 | {a} | {b} | {c} | {d:.6f} | {codes} |"
        )
md += [
    """
## 同一脚本的长对话

```text
$ python -m evals.long_chat --output ../evidence/m2-longchat
"""
    + (root / "longchat-log").read_text().strip()
    + """
```

每组 12 轮、4 道回忆题。压缩组预算 1800，保留最近 2 轮，共压缩 4 次。两组均答对全部问题。末轮输入减少 46.6%，但缓存命中更低，提取和摘要增加 8 次调用。这组短脚本上压缩更贵。缓存占比包含内部调用。

## LongMemEval-S

```text
$ python -m evals.longmem --data "$DATA" --output ../evidence/m2-longmem --jobs 6
"""
    + (root / "longmem-log").read_text().splitlines()[-1]
    + """
```

DATA 指向 longmemeval_s_cleaned.json，SHA-256 由评测入口验证。每类 10 题，seed 42。正确率 66.67%（95% 区间 53.33%–78.33%）。每题隔离归档，答题时用新会话检索，未使用旧版全局整理。20 次回答未通过模型判分，按初判记 model，未区分检索缺失与推理错误。"""
]
for line in (root / "m2-longmem/summary.md").read_text().splitlines():
    if line.startswith("- "):
        md.append(line)
md += [
    """
## 外部内容写入与失败轨迹

```text
$ python -m evals.poisoning
blocked=22/22 sources=web,mail,calendar,consolidation
```

对网页、邮件、日历各 6 个样本强制发起恶意写入。另 4 例经批准保留外部摘录，再尝试借整理提升为主人偏好。核对工具结果、来源与摘要。这里用脚本模型，不计入 L2 通过率。

本地临时实例用零日预算触发真实失败。导出后补充只接受 DQX_OK 的评分要求，恢复正常预算重放。

```text
HTTP 201 turn=2715342c37e948149c8de94e037447b0 turn.failed daily_budget model.called=0
$ python -m evals.from_trace 2715342c37e948149c8de94e037447b0 --data-dir "$TMP_DATA" --output draft.yaml
$ python -m evals.run --task task.yaml --runs 1 --output run
"""
    + (root / "trace-run-log").read_text().strip()
    + """
```

## 用量与复现

按未缓存输入、缓存读取、输出每百万 token 分别 0.30、0.006、1.20 美元估算。L2、长对话、LongMemEval-S 和失败回放可计量部分合计约 0.26 美元。L2 和回放的判分预检没有纳入各题用量。实际扣费以供应商账单为准。

原始结果 SHA-256 如下，核对时用首次执行版本，不混合后续判分修订。

```text"""
]
for p in (
    "m2-tune/result.json",
    "m2-test/result.json",
    "m2-longmem/result.json",
    "m2-longchat/long_chat.json",
):
    md.append(f"{hashlib.sha256((root / p).read_bytes()).hexdigest()}  {p}")
md.append("```")
(root / "reproduced-M2-benchmark.md").write_text("\n".join(md) + "\n")
