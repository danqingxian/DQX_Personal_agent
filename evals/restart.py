"""Check live recovery. The operator kills the instance on the first delta."""

import os
import time
from uuid import uuid4

import httpx


def main() -> None:
    path = f"/api/sessions/restart-{uuid4().hex}"
    body = {
        "request_id": str(uuid4()),
        "input": "Write a numbered list of 80 different short tips about planting flowers, one per line.",
    }
    with httpx.Client(
        base_url=os.environ["DQX_URL"],
        headers={"Authorization": "Bearer " + os.environ["DQX_TOKEN"]},
        timeout=45,
        trust_env=False,
    ) as client:
        submit = path + "/threads/main/turns"
        turn = client.post(submit, json=body).raise_for_status().json()["turn"]["id"]
        with client.stream("GET", path + "/events") as response:
            response.raise_for_status()
            for line in response.iter_lines():
                if line == "event: delta":
                    print("first delta: kill the serving process now", flush=True)
                    break
            else:
                raise SystemExit("No preview received")
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            time.sleep(0.5)
            try:
                state = client.get(path + "/snapshot").raise_for_status().json()
            except httpx.TransportError:
                continue
            if not state["turns"]:
                break
        else:
            raise SystemExit("No successful recovery")
        receipt = client.post(submit, json=body)
        original = receipt.json()["turn"]
        assert receipt.status_code == 200 and original["id"] == turn
        assert original["status"] == "SUCCEEDED" and original["runs"] == 2
        messages = state["messages"]
        assert [m["role"] for m in messages] == ["user", "assistant"]
        assert all(m["turn"] == turn for m in messages)
        assert messages[-1]["content"][0]["text"].strip()
        print("restart PASS: same turn, runs=2, SUCCEEDED, one complete reply")


if __name__ == "__main__":
    try:
        main()
    except httpx.HTTPError as error:
        raise SystemExit(type(error).__name__) from None
