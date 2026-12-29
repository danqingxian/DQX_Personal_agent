# /// script
# requires-python = ">=3.12"
# dependencies = ["lark-oapi==1.7.5"]
# ///
"""Optional relay for a dedicated application. Never share a live connection."""

import os
import urllib.error
import urllib.request

import lark_oapi as lark
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    P2CardActionTriggerResponse,
)


def relay(event: object) -> None:
    data = lark.JSON.marshal(event)
    if not data:
        raise ValueError("Missing event envelope")
    endpoint = (
        f"http://localhost:{int(os.environ['DQX_PORT'])}/api/channels/feishu/events"
    )
    request = urllib.request.Request(
        endpoint,
        data.encode(),
        {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + os.environ["DQX_TOKEN"],
        },
    )
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
            request, timeout=2
        ) as response:
            response.read()
    except urllib.error.HTTPError as exc:
        if exc.code not in (400, 403, 409):
            raise


def button(event: object) -> P2CardActionTriggerResponse:
    relay(event)
    return P2CardActionTriggerResponse({})


def main() -> None:
    handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(relay)
        .register_p2_card_action_trigger(button)
        .build()
    )
    lark.ws.Client(
        os.environ["DQX_FEISHU_APP"],
        os.environ["DQX_FEISHU_SECRET"],
        event_handler=handler,
        log_level=lark.LogLevel.ERROR,
    ).start()


if __name__ == "__main__":
    main()
