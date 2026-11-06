#!/usr/bin/env bash
# Run on the existing production host, from an Alibaba Cloud console terminal.
set -euo pipefail
repo=/opt/deepseek-bot
commit=89e9ab6c7f48807ef44d9d9d0604711ecdbbccae
expected=64159c45afeccd59aee45315ab24e81bfe65ba47c0906ba4a1c20d31e0992a6c
target="$repo/core/claimers/vbipay.py"
python="$repo/.venv/bin/python"
test -f "$target"
test -x "$python"
systemctl is-active --quiet hongbao.service
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
# Reuse the production checkout's existing Git authentication and fetched objects.
# Do not reset, pull, switch branches or overwrite unrelated production changes.
if git -C "$repo" cat-file -e "$commit:core/claimers/vbipay.py" 2>/dev/null; then
 git -C "$repo" show "$commit:core/claimers/vbipay.py" > "$stage/vbipay.py"
else
 echo 'Required commit is missing. Run git fetch origin main in the production checkout first.' >&2
 exit 1
fi
printf '%s  %s\n' "$expected" "$stage/vbipay.py" | sha256sum --check --status
"$python" -m py_compile "$stage/vbipay.py"
backup="/opt/ngzy-plus-backups/$(date -u +%Y%m%dT%H%M%SZ)-$$"
install -d -m 700 "$backup"
cp -p "$target" "$backup/vbipay.py"
printf 'Backup saved: %s\n' "$backup/vbipay.py"
# These are the only new or raised runtime requirements of this change.
"$python" -m pip install --upgrade-strategy only-if-needed \
 'numpy>=1.26' 'opencv-python-headless>=4.10' 'playwright>=1.51'
# The installed Playwright version needs its matching browser revision.
"$python" -m playwright install chromium
"$python" -c 'import cv2, numpy; from playwright.async_api import async_playwright'
started=$(date -u '+%Y-%m-%d %H:%M:%S UTC')
# Atomic replacement, preserving production file ownership and permissions.
cp "$stage/vbipay.py" "$stage/verified.py"
TARGET_FILE="$target" SOURCE_FILE="$stage/verified.py" "$python" - <<'PY'
import os, shutil, tempfile
from pathlib import Path
target = Path(os.environ['TARGET_FILE'])
original = target.stat()
fd, tmp = tempfile.mkstemp(prefix='.vbipay-deploy-', dir=target.parent)
try:
    with os.fdopen(fd, 'wb') as f, open(os.environ['SOURCE_FILE'], 'rb') as src:
        shutil.copyfileobj(src, f)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, original.st_mode & 0o777)
    os.chown(tmp, original.st_uid, original.st_gid)
    os.replace(tmp, target)
finally:
    if os.path.exists(tmp):
        os.unlink(tmp)
PY
# Check only this host's local health endpoint; never print logs with account data.
for attempt in {1..15}; do
 if journalctl -u hongbao.service --since "$started" --no-pager -o cat | \
   "$python" -c 'import sys; lines=sys.stdin.read().splitlines(); sys.exit(0 if any("热重载 core.claimers.vbipay:" in line and "失败" not in line for line in lines) else 1)'; then
  echo 'VBiPay hot reload observed.'
  break
 fi
 if [ "$attempt" = 15 ]; then
  echo 'File installed, but hot reload was not confirmed. No service restart was performed.' >&2
  exit 2
 fi
 sleep 1
done
systemctl is-active --quiet hongbao.service
curl --fail --silent --show-error --max-time 10 http://127.0.0.1:8000/api/health | \
 "$python" -c 'import json,sys; assert json.load(sys.stdin).get("ok") is True; print("Backend health: PASS")'
echo 'Deployment checks passed. A real VBiPay claim still needs validation on this host.'
printf 'Rollback command: cp -p %q %q\n' "$backup/vbipay.py" "$target"
