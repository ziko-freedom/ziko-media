#!/usr/bin/env bash
# Removes ZIKO Media. Data (/var/lib/ziko-media) and settings are kept unless --purge is given.
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "run with sudo" >&2; exit 1; }
systemctl disable --now ziko-media ziko-media-backup.timer 2>/dev/null || true
rm -f /etc/systemd/system/ziko-media.service /etc/systemd/system/ziko-media-backup.service \
  /etc/systemd/system/ziko-media-backup.timer /usr/local/bin/ziko-media
systemctl daemon-reload
rm -rf /opt/ziko-media
if [[ "${1:-}" == "--purge" ]]; then
  rm -rf /var/lib/ziko-media /etc/ziko-media
  userdel ziko-media 2>/dev/null || true
  echo "ZIKO Media removed, including data and settings."
else
  echo "ZIKO Media removed. Kept: /var/lib/ziko-media (files) and /etc/ziko-media (settings)."
fi
