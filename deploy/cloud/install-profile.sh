#!/bin/bash
set -euo pipefail
profile=$(mktemp)
trap 'rm -f "$profile"' EXIT
curl -fsSL https://raw.githubusercontent.com/microsoft/playwright/v1.56.1/utils/docker/seccomp_profile.json -o "$profile"
echo "cc3e61cabda6bbc1e53e54d27ba4d55a9d3be829b6dd1a596f4a7b31b1cc7849  $profile" | sha256sum -c -
install -m 644 "$profile" /etc/dqx-next/chromium-seccomp.json
python3 - <<'PY' > /etc/dqx-next/loopback.env
from ipaddress import ip_address
from socket import gethostbyname
address = ip_address(gethostbyname('localhost'))
if not address.is_loopback:
    raise SystemExit('Expected a loopback address')
print(f'DQX_LOOPBACK={address}')
PY
