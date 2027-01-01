#!/usr/bin/env bash
# Push source from the Linux repo to the Windows execution host.
#
# Usage:
#   scripts/push_to_win.sh                    # default target
#   scripts/push_to_win.sh someone@1.2.3.4   # explicit user@host
#
# config.py is deliberately NOT synced: the Windows laptop owns its own copy
# (machine-specific camera IDs/resolution). tests/ IS synced so parity checks
# can run on Windows.
#
# sc4pro_protocol.py and sc4pro_driver.py ARE synced: lm_probe.py and
# voicecaddie_lm.py import them, so the Windows host needs them alongside.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET="${1:-drtod@192.168.1.13}"
WIN_DIR='C:\Users\drtod\Documents\github\GolfSwingAnalyzer'

cd "$REPO"

# Windows tar.exe unpacks relative paths into the ssh session's cwd, which is
# the remote user's home directory — so `cd /d` into the repo dir FIRST.
# Without this, every file lands in C:\Users\<user>\ (hit this once already).
tar czf - \
  --exclude='__pycache__' --exclude='*.pyc' --exclude='.pytest_cache' \
  golf_swing_analyzer.py swing_detection.py run_analyzer.py metrics_writer.py run_batch.bat \
  lm_probe.py sc4pro_protocol.py sc4pro_driver.py voicecaddie_lm.py club_window.py requirements.txt README.md tests/ \
  | ssh -o BatchMode=yes "$TARGET" "cd /d $WIN_DIR && tar xzf -"

echo "Pushed to $TARGET:$WIN_DIR"
ssh -o BatchMode=yes "$TARGET" "dir /b $WIN_DIR"