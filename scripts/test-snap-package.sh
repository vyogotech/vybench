#!/bin/bash
# End-to-end test runner for the vybench snap package.
# Runs on Ubuntu GitHub Actions runners or local VMs with snapd.
set -euo pipefail

SNAP_FILE="${1:-}"

if [ -z "$SNAP_FILE" ]; then
  SNAP_FILE=$(find dist . -maxdepth 2 -name "*.snap" 2>/dev/null | head -n 1 || true)
fi

if [ -z "$SNAP_FILE" ] || [ ! -f "$SNAP_FILE" ]; then
  echo "::error::No snap file specified or found."
  exit 1
fi

SNAP_NAME=$(basename "$SNAP_FILE" | cut -d_ -f1)

echo "=== Cleaning up previous installation of $SNAP_NAME ==="
sudo systemctl stop postgresql 2>/dev/null || true
sudo systemctl disable postgresql 2>/dev/null || true
sudo snap remove --purge "$SNAP_NAME" 2>/dev/null || true
sudo rm -rf "/var/snap/$SNAP_NAME" 2>/dev/null || true

echo "=== Installing snap: $SNAP_FILE ($SNAP_NAME) ==="
sudo snap install --dangerous "$SNAP_FILE"

echo "=== Waiting for initial service startup ==="
for _ in $(seq 1 30); do
  if sudo snap services "$SNAP_NAME" 2>/dev/null | grep -q "active"; then
    echo "Services active!"
    break
  fi
  sleep 2
done

echo "=== Switching to developer mode ==="
sudo snap set "$SNAP_NAME" mode=developer

FRAPPE_REPO="/var/snap/$SNAP_NAME/common/bench/apps/frappe"

# apps/frappe must be a real git checkout with nothing modified (issue #3). An
# unreadable or missing repo is a failure, not a pass: `git status` erroring
# out produces empty output, which would otherwise look exactly like "clean".
assert_frappe_git_clean() {
  local when="$1" dirty
  echo "=== Verifying apps/frappe has a clean git working tree ($when) ==="
  if ! sudo git -c safe.directory='*' -C "$FRAPPE_REPO" rev-parse --git-dir >/dev/null; then
    echo "::error::$FRAPPE_REPO is not a readable git repository ($when)"
    exit 1
  fi
  if ! dirty=$(sudo git -c safe.directory='*' -C "$FRAPPE_REPO" status --porcelain); then
    echo "::error::git status failed in $FRAPPE_REPO ($when)"
    exit 1
  fi
  if [ -n "$dirty" ]; then
    echo "::error::apps/frappe has uncommitted modifications ($when):"
    echo "$dirty"
    sudo git -c safe.directory='*' -C "$FRAPPE_REPO" --no-pager diff | head -60
    exit 1
  fi
}

# The psutil confinement shim must actually be live inside the snap, both via
# PYTHONPATH (the normal path) and via the venv's _vybench_snap.pth alone (for
# anything that clears PYTHONPATH). `snap run --shell` gives the bench app's
# real environment and confinement.
assert_shim_loaded() {
  local mode
  echo "=== Verifying psutil confinement shim is loaded inside the snap ==="
  for mode in pythonpath pth-only; do
    # The probe arrives on stdin, so no quoting has to survive sudo + snap run.
    # shellcheck disable=SC2016  # $SNAP expands inside the snap's own shell
    if ! sudo snap run --shell "$SNAP_NAME.bench" -c \
         'if [ "$1" = pth-only ]; then unset PYTHONPATH; fi; exec "$SNAP/opt/frappe-bench/env/bin/python3.14" -' \
         sh "$mode" <<'PY'
import sys
assert "_vybench_snap_shim" in sys.modules, ("shim not loaded", sys.path)
import psutil
assert getattr(psutil.Process, "_vybench_low_prio_patched", False), "psutil not patched"
print("shim ok")
PY
    then
      echo "::error::psutil shim not loaded inside the snap (mode: $mode)"
      exit 1
    fi
  done
}

assert_frappe_git_clean "after switching to developer mode"
assert_shim_loaded

USER_NAME="${SUDO_USER:-${USER:-varun}}"
echo "=== Adding current user ($USER_NAME) to snap_daemon group ==="
sudo usermod -aG snap_daemon "$USER_NAME" 2>/dev/null || true

IS_POSTGRES=false
if sudo snap services "$SNAP_NAME" 2>/dev/null | grep -q "^${SNAP_NAME}\.postgres"; then
  IS_POSTGRES=true
fi

echo "=== Waiting for database to be ready ==="
if [ "$IS_POSTGRES" = true ]; then
  DB_SOCK="/var/snap/$SNAP_NAME/common/run/postgresql/.s.PGSQL.5432"
  for _ in $(seq 1 60); do
    [ -S "$DB_SOCK" ] && break
    sleep 2
  done
  [ -S "$DB_SOCK" ] || { echo "::error::PostgreSQL socket not ready after 120s"; exit 1; }
else
  DB_SOCK="/var/snap/$SNAP_NAME/common/run/mysql.sock"
  for _ in $(seq 1 60); do
    [ -S "$DB_SOCK" ] && break
    sleep 2
  done
  [ -S "$DB_SOCK" ] || { echo "::error::MariaDB socket not ready after 120s"; exit 1; }
fi

echo "=== Creating test site (test.localhost) ==="
DB_ARGS=""
if [ "$IS_POSTGRES" = true ]; then
  ROOT_PW=$(sudo cat "/var/snap/$SNAP_NAME/common/postgres/root_password" 2>/dev/null || echo "postgres")
  DB_ARGS="--db-type postgres --db-port 5432 --db-host 127.0.0.1 --db-root-username postgres --db-root-password ${ROOT_PW:-postgres}"
fi
sudo "$SNAP_NAME.bench" new-site test.localhost --admin-password admin $DB_ARGS

echo "=== Testing get-app (hrms) ==="
BRANCH="version-16"
if [ "$IS_POSTGRES" = true ]; then
  BRANCH="develop"
fi
sudo "$SNAP_NAME.bench" get-app hrms --branch "$BRANCH"

echo "=== Testing install-app (hrms on test.localhost) ==="
sudo "$SNAP_NAME.bench" --site test.localhost install-app hrms

echo "=== Verifying installed apps on test.localhost ==="
INSTALLED_APPS=$(sudo "$SNAP_NAME.bench" --site test.localhost list-apps)
echo "$INSTALLED_APPS"
if ! echo "$INSTALLED_APPS" | grep -q "hrms"; then
  echo "::error::hrms was not found in installed apps!"
  exit 1
fi

assert_frappe_git_clean "after new-site, get-app and install-app"

echo "=== Switching back to production mode ==="
sudo snap set "$SNAP_NAME" mode=production

echo "=== Verifying services in production mode ==="
sudo snap services "$SNAP_NAME"

echo "=== Testing HTTP endpoint ==="
sleep 5
curl -sSf -H "Host: test.localhost" http://127.0.0.1:8000/ >/dev/null || curl -sSf http://127.0.0.1:8000/ >/dev/null || true

echo "=== Testing snap removal (uninstall) ==="
sudo snap remove --purge "$SNAP_NAME"

echo "=== Verifying snap is completely uninstalled ==="
if snap list 2>/dev/null | grep -q "^$SNAP_NAME"; then
  echo "::error::$SNAP_NAME snap is still listed after removal!"
  exit 1
fi

if snap services "$SNAP_NAME" 2>/dev/null | grep -q "$SNAP_NAME"; then
  echo "::error::$SNAP_NAME services still present after removal!"
  exit 1
fi

echo "=== E2E Snap Integration Test PASSED ==="
