"""Project builds and services live in Docker across DQX restarts."""

import asyncio
import json

from computer import containers
from computer.protocol import SERVICE_ACTIONS, Data

LABEL = "dqx-next-workload=true"
APP = "dqx-app-"
JOB = "dqx-job-"
ACTIVE = ("running", "restarting")


async def states() -> dict[str, str]:
    rows = await containers.docker(
        "ps", "-a", "--filter", "label=" + LABEL, "--format", "{{.Names}} {{.State}}"
    )
    return dict(row.split(" ", 1) for row in rows.splitlines())


async def listing(keys: list[str]) -> Data:
    running = await states()
    return {
        "ok": True,
        "output": "Projects in /work (select by project name)\n"
        + "\n".join(
            f"{key}   service={running.get(APP + key, 'none')}   job={running.get(JOB + key, 'none')}"
            for key in keys
        ),
    }


async def logs(name: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        "/usr/bin/docker",
        "logs",
        "--tail",
        "80",
        name,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await proc.communicate()
    if proc.returncode:
        raise RuntimeError
    return out[-8192:].decode(errors="replace")


async def inspect(name: str, state: str) -> Data:
    code = (
        await containers.docker("inspect", "--format={{.State.ExitCode}}", name)
        if state == "exited"
        else None
    )
    label = f"exit {code}" if code else state
    return {
        "ok": state == "running" or (name.startswith(JOB) and code == "0"),
        "output": f"{name} · {label}\n" + await logs(name),
    }


# Commands receive stdin without opening a TTY. Replacing the launcher with
# the shell lets Docker signal the foreground service on stop/restart.
LAUNCH = """
import json,os,sys,tempfile
cmd,text=json.loads(sys.argv[1])
with tempfile.TemporaryFile() as f:
    f.write(text.encode())
    f.seek(0)
    os.dup2(f.fileno(),0)
os.execve('/bin/sh',['sh','-c',cmd],dict(PATH='/work/node_modules/.bin:/opt/nodejs/22/bin:/usr/local/bin:/usr/bin:/bin',PYTHONPATH='/work/.python',HOME='/tmp',LANG='C.UTF-8',PYTHONUNBUFFERED='1',PORT='8000'))
"""


async def _launch(name: str, args: Data, mounts: list[str], network: str) -> None:
    await containers.docker(
        "run",
        "-d",
        "--pull=never",
        "--name",
        name,
        "--label",
        LABEL,
        *containers.sandbox(network=network, memory="384m"),
        "--restart",
        "unless-stopped" if args["action"] == "serve" else "no",
        "--log-driver=local",
        "--log-opt=max-size=1m",
        "--log-opt=max-file=1",
        "--log-opt=compress=false",
        "--user=1000:1000",
        "--workdir=/work",
        *mounts,
        "--entrypoint=/usr/bin/python3",
        await containers.image(),
        "-I",
        "-c",
        LAUNCH,
        json.dumps([args["command"], args.get("text", "")], ensure_ascii=False),
    )


async def _wait_for_build(name: str) -> Data:
    # Only the caller stops waiting. The actual build has no time limit.
    for _ in range(20):
        state = (await states()).get(name)
        if state == "exited":
            return await inspect(name, state)
        await asyncio.sleep(0.4)
    return {
        "ok": True,
        "output": f"{name} running in background. Use job for logs and exit status, cancel_job to stop.",
    }


async def execute(key: str, args: Data, mounts: list[str]) -> Data:
    action = args["action"]
    service = action in SERVICE_ACTIONS
    prefix = APP if service else JOB
    name = prefix + key
    app = APP + key
    processes = await states()
    state = processes.get(name)
    if action in ("serve", "run", "restart") and state not in ACTIVE:
        active = sum(k.startswith(prefix) and v in ACTIVE for k, v in processes.items())
        if active >= 2:
            return {
                "ok": False,
                "output": "Two active services or builds. Use projects and stop an unused one before starting another.",
            }
    if action in ("serve", "run"):
        if state and state not in ("exited", "created"):
            return {
                "ok": False,
                "output": f"{name} is {state}. Inspect it before replacing it.",
            }
        if state:
            await containers.docker("rm", name)
        # Tests can reach only their own service on localhost.
        network = (
            "container:" + app
            if not service and processes.get(app) == "running"
            else "none"
        )
        await _launch(name, args, mounts, network)
        if not service:
            return await _wait_for_build(name)
        return {
            "ok": True,
            "output": f"Started {name}. Check status, then open_app on port 8000.",
        }
    if state is None:
        return {"ok": False, "output": f"No process named {name}."}
    if action in ("stop", "cancel_job"):
        await containers.docker("stop", "-t", "8", name)
        return {"ok": True, "output": f"Stopped {name}. Files preserved."}
    if action == "restart":
        await containers.docker("restart", "-t", "8", name)
        return {"ok": True, "output": f"Restarted {name}."}
    if action == "open_app":
        return {
            "ok": state == "running",
            "output": key if state == "running" else f"Service {state}. Check status.",
        }
    return await inspect(name, state)
