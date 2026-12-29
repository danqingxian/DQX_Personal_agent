#!/bin/bash
# Provision only a new, dedicated image. Never format an existing file or device.
set -euo pipefail
cd "$(dirname "$0")"
root=/var/lib/dqx-next-computer
image="$root/projects.img"
test -d "$root"
if [[ ! -e "$image" ]]; then
  tmp=$(mktemp "$root/.projects.XXXXXXXX")
  trap 'rm -f "$tmp"' EXIT
  fallocate -l 2G "$tmp"
  mkfs.ext4 -q -m 0 -E nodiscard "$tmp"
  ln -T "$tmp" "$image"
fi
install -m 644 var-lib-dqxprojects.mount dqx-cloud-apps.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now var-lib-dqxprojects.mount
mountpoint -q /var/lib/dqxprojects
chmod 700 /var/lib/dqxprojects
systemctl enable --now dqx-cloud-apps.service
