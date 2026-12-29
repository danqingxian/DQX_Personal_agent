"""Compare two repeated prefixes. Never log credentials or request content."""

import asyncio
import os
from uuid import uuid4

import httpx


async def main() -> None:
    async with httpx.AsyncClient(timeout=60, trust_env=False) as http:
        for marked in (False, True):
            prefix = (
                uuid4().hex
                + "\n"
                + "A single neutral sentence for prefix caching. " * 220
            )
            block: dict[str, object] = {"type": "text", "text": prefix}
            if marked:
                block["cache_control"] = {"type": "ephemeral"}
            for i in (1, 2):
                res = await http.post(
                    os.environ["DQX_MODEL_BASE_URL"].rstrip("/") + "/v1/messages",
                    headers={
                        "x-api-key": os.environ["DQX_MODEL_API_KEY"],
                        "anthropic-version": "2023-06-01",
                    },
                    json={
                        "model": os.environ["DQX_MODEL"],
                        "system": [block],
                        "messages": [{"role": "user", "content": "Reply only OK."}],
                        "max_tokens": 16,
                        "thinking": {"type": "disabled"},
                    },
                )
                if not res.is_success:
                    print(f"{marked=} {i=} status={res.status_code}")
                    break
                print(f"{marked=} {i=}", res.json()["usage"], flush=True)
                if i == 1:
                    await asyncio.sleep(3)


if __name__ == "__main__":
    asyncio.run(main())
