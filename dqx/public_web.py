"""Narrow automatic navigation shared by the policy and the desktop link resolver."""

import re
from urllib.parse import urlsplit

# A GET can still consume a sign-in link, unsubscribe someone or mutate an
# account. Leave forms, opaque links, credentials and query strings to review.
_ACCOUNT = re.compile(
    r"(?:^|[./_-])(?:auth|oauth2?|login|logout|signin|signout|accounts?|settings|"
    r"delete|remove|revoke|reset|confirm|accept|approve|unsubscribe|activate|verify|"
    r"authorize|callback|checkout|pay|purchase|orders?|buy|invite|send|share|upload|"
    r"token|password|keys?|admin|webhooks?|redeem|cancel|submit)(?:[./_-]|$)",
    re.IGNORECASE,
)


def public_address(url: object) -> bool:
    if not isinstance(url, str) or not re.fullmatch(
        r"https://[a-zA-Z0-9.-]+(?:/[a-zA-Z0-9._~/,:@+-]*)?", url
    ):
        return False
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    return (
        len(url) <= 320
        and bool(re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,24}", host))
        and not host.endswith((".localhost", ".internal", ".local"))
        and not _ACCOUNT.search(host + parsed.path)
        and not re.search(r"[a-zA-Z0-9]{32,}|//|\.\.", parsed.path)
    )
