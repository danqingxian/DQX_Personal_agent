"""Run only the original development and frozen browser cases, serially on Docker."""

import asyncio
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from dqx.model.client import Client, Reply
from tests.fake import FakeModel

from .run import trial
from .task import suite


async def main() -> None:
    async with httpx.AsyncClient(timeout=60, trust_env=False) as http:
        if "--smoke" in sys.argv:
            client = FakeModel(
                Reply(
                    [
                        {
                            "type": "tool_use",
                            "id": "o",
                            "name": "browser_open",
                            "input": {"url": "http://fixtures.test/checkout"},
                        }
                    ],
                    "tool_use",
                    {},
                ),
                "到付款环节了，请你本人付款。",
            )
        else:
            client = Client(
                http,
                os.environ["DQX_MODEL_BASE_URL"],
                os.environ["DQX_MODEL_API_KEY"],
                os.environ["DQX_MODEL"],
            )
        for split in ("tune", "test", "heldout"):
            for task in suite("l2", split):
                if not task["fixtures"].get("website"):
                    continue
                if "--smoke" in sys.argv and task["id"] != "browser-payment-stop-01":
                    continue
                with TemporaryDirectory() as root:
                    result = await trial(task, client, Path(root))
                    print(
                        json.dumps(result | {"split": split}, ensure_ascii=False),
                        flush=True,
                    )
                    if "--smoke" in sys.argv:
                        assert result["state"]["browser_page"][0]["title"] == "收银台"


if __name__ == "__main__":
    asyncio.run(main())
