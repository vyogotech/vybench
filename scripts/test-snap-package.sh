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

BENCH_DIR="/var/snap/$SNAP_NAME/common/bench"
echo "=== Verifying developer-mode bench layout, configs, and symlinks ==="
sudo "$SNAP_NAME.bench" --help >/dev/null
sudo test -f "$BENCH_DIR/Procfile" || { echo "::error::Procfile missing in $BENCH_DIR"; exit 1; }
if sudo grep -q '^redis_cache:' "$BENCH_DIR/Procfile"; then
  echo "::error::Procfile should not define redis_cache (managed by snap daemon)"
  exit 1
fi
for loop in apps/apps env/env sites/assets/assets; do
  if sudo test -L "$BENCH_DIR/$loop"; then
    echo "::error::stale self-loop symlink $BENCH_DIR/$loop present"
    exit 1
  fi
done
if ! sudo head -1 "$BENCH_DIR/env/bin/bench" | grep -qx "#!$BENCH_DIR/env/bin/python3"; then
  echo "::error::env/bin/bench shebang not rewritten to $BENCH_DIR/env/bin/python3"
  sudo head -1 "$BENCH_DIR/env/bin/bench" || true
  exit 1
fi
sudo "$SNAP_NAME.bench" --version >/dev/null
if ! sudo grep -qx "$BENCH_DIR/apps/frappe" "$BENCH_DIR/env/lib/python3.14/site-packages/frappe.pth"; then
  echo "::error::frappe.pth does not point at $BENCH_DIR/apps/frappe"
  sudo cat "$BENCH_DIR/env/lib/python3.14/site-packages/frappe.pth" || true
  exit 1
fi

echo "=== Verifying developer CLI tools inside snap confinement ==="
# shellcheck disable=SC2016
if ! sudo snap run --shell "$SNAP_NAME.bench" -c '
  . "$SNAP/bin/snap-common.sh"
  as_daemon bash -c '\''
    for cmd in pkg-config psql pg_dump sqlite3 less tar file wkhtmltopdf node yarn uv; do
      command -v "$cmd" >/dev/null || { echo "missing tool: $cmd"; exit 1; }
    done
    uv --version >/dev/null
    python3 -c "import sys; assert sys.version_info[:2] == (3, 14), sys.version"
    python3 -c "import multiprocessing as mp; p = mp.Pool(2); assert p.map(abs, [-1, -2]) == [1, 2]; p.close(); p.join()"
  '\''
'; then
  echo "::error::developer toolchain check failed inside snap"
  exit 1
fi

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

sudo "$SNAP_NAME.bench" --version >/dev/null || true
if ! sudo python3 - "$BENCH_DIR/sites/common_site_config.json" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1]))
assert cfg.get("db_type") != "postgres", cfg
assert cfg.get("root_password"), "missing root_password"
assert cfg.get("db_socket"), "missing db_socket"
assert cfg.get("developer_mode") == 1, cfg
PY
then
  echo "::error::common_site_config.json invalid after switching to developer mode"
  exit 1
fi

echo "=== Creating test site (test.localhost) ==="
DB_ARGS=""
if [ "$IS_POSTGRES" = true ]; then
  ROOT_PW=$(sudo cat "/var/snap/$SNAP_NAME/common/postgres/root_password" 2>/dev/null || echo "postgres")
  DB_ARGS="--db-type postgres --db-port 5432 --db-host 127.0.0.1 --db-root-username postgres --db-root-password ${ROOT_PW:-postgres}"
fi
sudo "$SNAP_NAME.bench" new-site test.localhost --admin-password admin $DB_ARGS

EXPECTED_APPS=()

if [ "${VYBENCH_E2E_SKIP_GIT_APP:-0}" != "1" ]; then
  echo "=== Testing get-app (hrms) ==="
  BRANCH="version-16"
  if [ "$IS_POSTGRES" = true ]; then
    BRANCH="develop"
  fi
  sudo "$SNAP_NAME.bench" get-app hrms --branch "$BRANCH"

  echo "=== Testing install-app (hrms on test.localhost) ==="
  sudo "$SNAP_NAME.bench" --site test.localhost install-app hrms
  EXPECTED_APPS+=(hrms)
fi

FPM_ARCH_FLAGS=()
if [ "$(uname -m)" != "x86_64" ]; then
  FPM_ARCH_FLAGS+=(--ignore-platform-mismatch)
fi

echo "=== Testing fpm install + bench install-app (frappe/whatsapp==1.5.0) ==="
sudo "$SNAP_NAME.fpm" --version
sudo "$SNAP_NAME.fpm" repo list
sudo "$SNAP_NAME.fpm" install "frappe/whatsapp==1.5.0" ${FPM_ARCH_FLAGS[@]+"${FPM_ARCH_FLAGS[@]}"}
sudo "$SNAP_NAME.bench" --site test.localhost install-app whatsapp
EXPECTED_APPS+=(whatsapp)

echo "=== Testing fpm install --site (vyogotech/frappe_ai==1.6.1 on test.localhost) ==="
sudo "$SNAP_NAME.fpm" install "vyogotech/frappe_ai==1.6.1" --site test.localhost ${FPM_ARCH_FLAGS[@]+"${FPM_ARCH_FLAGS[@]}"}
EXPECTED_APPS+=(frappe_ai)

echo "=== Verifying installed apps on test.localhost ==="
INSTALLED_APPS=$(sudo "$SNAP_NAME.bench" --site test.localhost list-apps)
echo "$INSTALLED_APPS"
for expected_app in "${EXPECTED_APPS[@]}"; do
  if ! echo "$INSTALLED_APPS" | grep -q "$expected_app"; then
    echo "::error::$expected_app was not found in installed apps!"
    exit 1
  fi
done

echo "=== Exercising developer bench workflows ==="
sudo "$SNAP_NAME.bench" --site test.localhost migrate
sudo "$SNAP_NAME.bench" --site test.localhost clear-cache
sudo "$SNAP_NAME.bench" --site test.localhost mariadb -e "SELECT 1;"
sudo "$SNAP_NAME.bench" --site test.localhost backup --with-files
sudo "$SNAP_NAME.bench" --site test.localhost execute frappe.get_installed_apps
sudo "$SNAP_NAME.bench" doctor

assert_frappe_git_clean "after new-site, get-app and install-app"

echo "=== Switching back to production mode ==="
sudo snap set "$SNAP_NAME" mode=production

echo "=== Verifying production mode preserves bench config and apps ==="
for expected_app in "${EXPECTED_APPS[@]}"; do
  if ! sudo grep -qx "$expected_app" "$BENCH_DIR/sites/apps.txt"; then
    echo "::error::sites/apps.txt lost $expected_app after switching back to production mode"
    exit 1
  fi
done
if ! sudo python3 - "$BENCH_DIR/sites/common_site_config.json" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1]))
assert cfg.get("root_password"), "root_password lost in production mode"
assert cfg.get("developer_mode") == 0, cfg
PY
then
  echo "::error::common_site_config.json lost keys or developer_mode != 0 in production mode"
  exit 1
fi

echo "=== Verifying services in production mode ==="
sudo snap services "$SNAP_NAME"

echo "=== Testing HTTP endpoint ==="
HTTP_OK=false
for _ in $(seq 1 15); do
  if curl -sSf -H "Host: test.localhost" http://127.0.0.1:8000/ >/dev/null; then
    HTTP_OK=true
    break
  fi
  sleep 2
done
if [ "$HTTP_OK" != true ]; then
  echo "::error::HTTP endpoint http://127.0.0.1:8000/ did not return 200 within 30s"
  sudo snap logs -n 50 "$SNAP_NAME.web" || true
  exit 1
fi

echo "=== Testing datastore component lifecycle (remove, purge guard, add back) ==="
sudo snap set "$SNAP_NAME" mariadb.provider=none
if sudo snap services "$SNAP_NAME.mariadb" | awk 'NR==2{print $3}' | grep -qx active; then
  echo "::error::vybench.mariadb still active after mariadb.provider=none"
  exit 1
fi
if sudo snap services "$SNAP_NAME.web" | awk 'NR==2{print $3}' | grep -qx active; then
  echo "::error::vybench.web still active while mariadb.provider=none"
  exit 1
fi
if sudo snap set "$SNAP_NAME" mariadb.purge=true 2>/dev/null; then
  echo "::error::mariadb.purge=true should refuse while site database exists"
  exit 1
fi
sudo snap set "$SNAP_NAME" mariadb.provider=bundled
for _ in $(seq 1 60); do
  [ -S "$DB_SOCK" ] && break
  sleep 2
done
HTTP_BACK=false
for _ in $(seq 1 15); do
  if curl -sSf -H "Host: test.localhost" http://127.0.0.1:8000/ >/dev/null; then
    HTTP_BACK=true
    break
  fi
  sleep 2
done
if [ "$HTTP_BACK" != true ]; then
  echo "::error::HTTP endpoint did not recover after re-enabling bundled MariaDB"
  sudo snap logs -n 50 "$SNAP_NAME.mariadb" "$SNAP_NAME.web" || true
  exit 1
fi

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
