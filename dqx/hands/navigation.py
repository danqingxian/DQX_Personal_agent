"""Turn pointer coordinates into a bounded browser operation, never a raw click."""

import re
import shlex
from typing import Any

import httpx

from dqx.public_web import public_address

# The pinned AIO desktop exposes link geometry but omits the destination.
# Ask the same AT-SPI node for its URI without activating it or running page JS.
_URI = """import dbus,sys
bus=dbus.bus.BusConnection("unix:path=/run/user/1000/at-spi/bus_99.0")
print(bus.call_blocking(sys.argv[1],sys.argv[2],"org.a11y.atspi.Hyperlink","GetURI","i",(0,),timeout=1))"""


async def _link(client: httpx.AsyncClient, node: str) -> str | None:
    match = re.fullmatch(r"a:(:1\.\d{1,9}):(/org/a11y/atspi/accessible/\d{1,12})", node)
    if not match:
        return None
    command = shlex.join(["/usr/bin/python3", "-I", "-c", _URI, *match.groups()])
    response = await client.post(
        "/v1/shell/exec", json={"command": command, "user": "gem", "timeout": 3}
    )
    body = response.raise_for_status().json()
    data = body["data"]
    if body["success"] and data["exit_code"] == 0:
        url = data["output"].strip()
        if public_address(url):
            return url
    return None


def _hit(node: dict[str, Any], x: int, y: int) -> bool:
    box = node.get("bounds")
    return bool(
        box
        and node.get("source") == "native_a11y"
        and {"enabled", "showing", "visible"} <= set(node["states"])
        and box["x"] <= x < box["x"] + box["width"]
        and box["y"] <= y < box["y"] + box["height"]
    )


async def navigate(client: httpx.AsyncClient, x: int, y: int) -> dict[str, Any] | None:
    """A tab switch or a public GET. Ambiguous hits leave the desktop untouched."""
    if type(x) is not int or type(y) is not int:
        return None
    for role in ("page tab", "link"):
        response = await client.get(
            "/v2/computer/accessibility/nodes",
            params={"role": role, "limit": 300, "max_depth": 36},
        )
        tree = response.raise_for_status().json()
        if not tree["success"]:
            return None
        nodes = [
            n for n in tree["data"]["nodes"] if n["role"] == role and _hit(n, x, y)
        ]
        if not nodes:
            continue
        if len(nodes) != 1:
            return None
        node = nodes[0]
        attrs = node["attributes"]
        if role == "page tab":
            # Ctrl+9 would jump to the last tab. Don't interpret a close
            # button or a web page's ARIA tab as a native tab switch.
            index = str(attrs.get("posinset", ""))
            if (
                attrs.get("class") == "Tab"
                and "tag" not in attrs
                and re.fullmatch("[1-8]", index)
                and x < node["bounds"]["x"] + node["bounds"]["width"] - 42
            ):
                return {"action": "hotkey", "keys": "ctrl+" + index}
            return None
        if attrs.get("tag") == "a":
            url = await _link(client, node["node_id"])
            if url:
                return {"action": "open_url", "url": url}
    return None
