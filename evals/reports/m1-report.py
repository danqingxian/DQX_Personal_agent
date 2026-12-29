from pathlib import Path

base = Path("../evidence")


def out(key: str) -> str:
    return (base / ("m1-" + key)).read_text().strip()


def block(command: str, key: str) -> str:
    return "\n```text\n$ " + command + "\n" + out(key) + "\n```\n"


assert len(out("matrix-end").splitlines()) == 60
assert out("matrix-end") == out("verified")
assert out("compare2").endswith("\n".join(out("local").splitlines()[-3:]))
assert len(out("compare2").splitlines()) == 17
text = (
    """# M1 验收

2026-12-12，在项目根目录执行 `uv sync --frozen` 和 `source .venv/bin/activate`。对照框架由 uv 分别安装到独立环境。测试使用脚本模型和本地收件箱，不需要真实邮箱或模型密钥。

## 1. 离线检查
"""
    + block("scripts/check.sh", "check")
    + """
最后一项是分层检查。敏感信息扫描退出码 0，无输出。

## 2. 崩溃恢复

每次从新目录开始，在选定位置对工作进程发送 SIGKILL，核实退出信号和恢复前的投递数。临时目录、SQLite 日志、工作区和独立 SMTP 接收器保留。用新实例重开原库，注入时钟前进 31 秒使原租约到期，按请求号重交命令。只在续租场景缩短工作进程的唤醒间隔，生产环境仍每 10 秒续约。

所有场景都含一封需审批的邮件。safe 还要重写同一个文件，never 只发信，approval 在同批两个调用中拒绝一个批准一个，steer 在等待期间插话并验证回复，cancel 在执行完工具、生成最终回复时取消。投递不明时，模拟主人查看实际收件箱再核实。结果重放检查同时核对工具请求、结果记录、已应用结果的顺序和数量、邮件标识及唯一终态。4800 次成功、1200 次取消，每轮均只收到一封。

先前探针发现，插话唤醒时还没应用结果却命中了 tool.applied。修复为只在结果消息提交后触发，并加入投递数前置断言。另一次压力测试中父进程并发回收子进程，得到退出码 255，未计入通过数。改为只在事件循环内回收退出状态。下列为修正后完整运行。
"""
    + block("python scripts/crash.py --scenario all --runs 100", "matrix-end")
    + """
另对 HTTP 服务重跑 M0 的 500 次进程中断与 SSE 续读。
"""
    + block(
        'for p in submit.committed run.started model.streaming model.done reply.committed; do scripts/crash.py --point "$p" --runs 100 || exit 1; done',
        "http",
    )
    + """
## 3. 审批等待十分钟，重启两次

三个独立进程使用同一个目录，注入时钟依次为 100、400、700 秒。实际等待没有耗时十分钟。验证重启后的审批和 Turn 编号、事件时间差与投递数。
"""
    + block("python -m evals.approval", "approval")
    + """
## 4. 双进程竞争

每个 Turn 两进程各尝试一次。补充测试覆盖时钟回拨和旧持有者过期后的写入。
"""
    + block("python -m evals.contention --turns 100", "writers")
    + """
## 5. 等审批时插话

检查同一 Turn 收到新问题并作答，卡片保持打开，批准后只执行一次，重新提交相同请求号也没有新 Turn。
"""
    + block(
        "pytest -q tests/test_steer.py::test_submit_while_waiting_preserves_the_original_approval",
        "steer",
    )
    + """
## 6. 四种实现的崩溃对照

一条请求触发一次发信，外部接收器只追加记录，不按键去重。tool:before 在工具开始、投递前，tool:after 在投递后、工具返回前，model:after 在最后一次模型给出文本、框架提交前。每轮校验触发位置、信号、重启前投递数和恢复结果。触发线程在发出 SIGKILL 后停在原地。父进程逐轮核对 LangGraph 两阶段实际传入的持久化模式。

- LangGraph 1.2.20、langgraph-checkpoint-sqlite 3.1.3、langchain-core 1.8.0。SqliteSaver 用相同线程调用 invoke(None)。初次对照出现 EmptyInputError。为保留这个结果，恢复时单列没有检查点可继续的轮次，不重交用户请求。未完成和零投递可同时计数。
- OpenAI Agents SDK 0.24.0。相同 SQLiteSession 重新提交请求，模型只根据持久化历史判断工具是否返回。
- Pydantic AI 2.68.0、DBOS 3.4.0。模型和工具为独立步骤，重启时由 DBOS 恢复未完成的工作流。
- DQX 用同一 Turn 恢复。不可重放的邮件结果不明时，会等待核实。模拟主人检查接收器后才会确认已发或允许再发。该人工步骤是本组零重复的重要前提。另三个框架按各自上述恢复路径运行，没有额外加入核实流程。

`python -m evals.crash_compare --runs 100`

"""
    + out("compare2")
    + """

本次投递后尚未记录结果时，三个对照框架均重复投递。LangGraph 异步模式在最终模型回复处也有重复。该数字取决于检查点与下一步的相对时序。表格只描述本机、所列版本、单工具和指定恢复策略下的样本。最后又对 DQX 单独复跑。
"""
    + block("python -m evals.crash_compare --adapter local --runs 100", "local")
    + """
## 7. 内核行数与复查
"""
    + block("wc -l dqx/runtime/*.py", "lines")
    + """
取消和失败共用交互关闭逻辑。重试耗尽仍有未确认的执行时，保留核实入口。队首按数据库接收顺序确定，系统时钟回拨也不能产生两个队首。三种情况均有回归测试。
"""
)
(base / "reproduced-M1.md").write_text(text)
