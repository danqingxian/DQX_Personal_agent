"""Release a changed agent loop while tasks are in flight, on three engines.

Written before the first run; the oracle and the change list are not to be edited
to fit a result.

Question. DQX's stated reason for its own runtime is that with a replay-based engine
a change to the agent loop has to wait for running tasks. What really happens to
tasks in flight, and what does it cost to make them survive?

The loop, the same on every engine. For each model reply: `check` the proposed call
with a policy service, `announce` it to the user, wait for approval if the path is
protected, `write`, and sleep if the tool says to come back later. After four writes
the model answers.

Tasks in flight. Twenty per cell: five places to stop, at each of the four
iterations. The places are: before a model call, after a model reply is saved,
during a tool (before its effect, so a crash alone never repeats anything), waiting
for approval, and in a timer. The old release is then killed with SIGKILL and the
new one starts on the same database. Four fresh tasks start on the new release.

Changes, all to the step right after the model reply. Some tasks have it next, some
have just done it, and all but the first iteration have it in their history.
  none       the control: the same loop again
  add        a `scan` step before `check`
  remove     no `check`
  reorder    `announce` before `check`
  arguments  write(path, text) becomes write(file, text, mode)
  rename     `check` becomes `vet`, everywhere the engine stores the name
  split      `check` becomes `classify` and then `decide`

Two versions of each change. "plain" is the new loop as one would write it with no
task in flight. "careful" adds what the engine's documentation asks for. The lines
that differ between the two are the compatibility code.

Correct means: the final answer lists all four receipts in order; `announce`,
`write` and each half of the policy check happened exactly once per iteration; and
work found in only one of the two loops (`scan`, or `check` once removed) at most
once. `check` and `vet` do both halves of the policy check.

A model that proposes a call the tool rejects sees the error and proposes it again
with the current arguments, on every engine. That costs another check, announcement
and approval, so it is not "correct", but it is counted apart from a stuck task.

Documentation read on 2026-12-22, for dbos 3.9.0 and langgraph 1.3.5:
  https://docs.dbos.dev/python/tutorials/upgrading-workflows
  https://docs.dbos.dev/python/reference/decorators (step names)
  https://docs.dbos.dev/production/workflow-recovery
  https://docs.langchain.com/oss/python/langgraph/backward-compatibility
  https://docs.langchain.com/oss/python/langgraph/graph-api (graph migrations)
"""
