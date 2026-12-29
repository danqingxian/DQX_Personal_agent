#!/bin/bash
set -euo pipefail

root=/opt/dqx-next
release=$(cd "$(dirname "$0")/.." && pwd -P)
[[ $release =~ ^/opt/dqx-next/releases/[0-9a-f]{40}$ ]]
exec 9>"$root/install.lock"
flock -n 9 || { echo "Another deployment is running" >&2; exit 1; }

envfile=/etc/dqx-next/service.env
[[ $(stat -c '%u:%g:%a' "$envfile") == 0:0:600 ]]
if ! id dqx-next >/dev/null 2>&1; then
  useradd --system --user-group --home-dir /var/lib/dqx-next --shell /usr/sbin/nologin dqx-next
fi

cd "$release"
# An API-only release has no frontend assets yet.
if [[ -d web/dist && -n $(ls -A web/dist) ]]; then
  test -s web/dist/index.html
else
  install -d -m 755 web/dist
fi
python=/opt/dqx-python/cpython-3.12.13-linux-x86_64-gnu/bin/python3.12
/usr/local/bin/uv sync --frozen --no-dev --no-python-downloads --python "$python"

# Validate the actual systemd environment before replacing a working release.
port=$(systemd-run --quiet --wait --pipe --collect --uid=dqx-next \
  --working-directory="$release" --property="EnvironmentFile=$envfile" \
  "$release/.venv/bin/python" -B -c '
from ipaddress import ip_address
from pathlib import Path
from dqx.app.config import Config
config = Config.from_env()
if config.host != "localhost" and not ip_address(config.host).is_loopback:
    raise SystemExit("Expected loopback host")
if config.data_dir != Path("/var/lib/dqx-next") or not config.port:
    raise SystemExit("Invalid data directory or port")
print(config.port)
')
pid=0
if systemctl is-active --quiet dqx-next.service; then
  pid=$(systemctl show --property=MainPID --value dqx-next.service)
fi
listeners=$(ss -Hlntp "sport = :$port")
if [[ -n $listeners ]] && grep -qv "pid=$pid," <<< "$listeners"; then
  echo "Port is in use" >&2
  exit 1
fi

if grep -qx 'DQX_COMPUTER=1' "$envfile"; then
  test -f "$release/computer/broker.py"
  # A mirror set in this shell is passed on; unset, the Dockerfile's own source is used.
  docker build --build-arg APK_MIRROR --build-arg NPM_REGISTRY \
    -t "dqx-next-browser:${release##*/}" "$release/computer"
  docker tag "dqx-next-browser:${release##*/}" dqx-next-browser:current
  install -m 644 deploy/dqx-next-computer.service /etc/systemd/system/
fi

ln -sfn "$release" "$root/current.new"
mv -Tf "$root/current.new" "$root/current"
install -m 644 deploy/dqx-next.service /etc/systemd/system/
systemctl daemon-reload
if grep -qx 'DQX_COMPUTER=1' "$envfile"; then
  systemctl enable dqx-next-computer.service
  systemctl restart dqx-next-computer.service
  for i in {1..20}; do
    [[ -S /run/dqx-next-computer/control.sock ]] && break
    sleep 1
  done
  test -S /run/dqx-next-computer/control.sock
  systemctl is-active --quiet dqx-next-computer.service
fi
systemctl enable dqx-next.service
systemctl restart dqx-next.service
for i in {1..20}; do
  if [[ $(curl --noproxy '*' -so /dev/null -w '%{http_code}' --max-time 2 \
      "http://localhost:$port/api/sessions/main/snapshot") == 401 ]]; then
    systemctl is-active dqx-next.service
    readlink "$root/current"
    exit 0
  fi
  sleep 1
done
echo "dqx-next failed its startup check" >&2
exit 1
