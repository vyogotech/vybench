#!/usr/bin/env bash
# Validate Snap payload and metadata against Canonical Snap Store publishing guidelines.
#
# Checks:
# 1. External / build-tree absolute symlinks (/root/parts/*, /build/*, /tmp/*)
# 2. Node.js node_modules symlinks in apps/*/*/public/node_modules
# 3. Shebang lines in virtualenv executables
# 4. pyvenv.cfg interpreter paths
# 5. File permissions on executable wrappers
# 6. MariaDB wrapper passes --no-defaults FIRST on every invocation (issue #4)
# 7. psutil confinement shim shipped, first on PYTHONPATH, and imported by
#    the venv's _vybench_snap.pth (issue #3)
#
# Usage:
#   scripts/validate-snap.sh [DIR_OR_SNAP_FILE]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET="${1:-}"

if [ -z "$TARGET" ]; then
  # Default search paths if not provided
  if [ -d "parts/frappe-bench/install" ]; then
    TARGET="parts/frappe-bench/install"
  elif [ -d "prime" ]; then
    TARGET="prime"
  elif [ -f "dist/vybench_amd64.snap" ]; then
    TARGET="dist/vybench_amd64.snap"
  elif ls dist/*.snap >/dev/null 2>&1; then
    TARGET="$(ls -1 dist/*.snap | head -1)"
  else
    echo "NOTE: No build directory or .snap file specified. Validating snapcraft.yaml rules statically."
    TARGET="snap/snapcraft.yaml"
  fi
fi

echo "==> Running Snap Pre-flight Validation on: $TARGET"
ERRORS=0

if [ -f "$TARGET" ] && [[ "$TARGET" == *.snap ]]; then
  echo "--- Inspecting built .snap package archive ---"
  if command -v unsquashfs >/dev/null 2>&1; then
    TEMP_DIR="$(mktemp -d)"
    trap 'rm -rf "$TEMP_DIR"' EXIT
    unsquashfs -d "$TEMP_DIR/extracted" "$TARGET" >/dev/null
    TARGET="$TEMP_DIR/extracted"
  else
    echo "WARNING: unsquashfs not installed; checking package file listing with snapcraft/tar if possible"
  fi
fi

if [ -f "$TARGET" ] && [[ "$TARGET" == *.yaml ]]; then
  echo "--- Static Validation of $TARGET ---"
  
  # Check 1: Ensure node_modules symlink cleanup is dynamic (find ... -name node_modules -delete)
  if grep -q 'find .* -name "node_modules" -delete' "$TARGET" || grep -q 'find .* -name node_modules -delete' "$TARGET"; then
    echo " [PASS] Dynamic node_modules symlink cleanup present in snapcraft.yaml"
  else
    echo " [FAIL] Missing dynamic node_modules symlink cleanup in snapcraft.yaml"
    ERRORS=$((ERRORS + 1))
  fi

  # Check 2: Ensure assertion against build-path symlinks is present
  if grep -q '/root/parts/' "$TARGET" && grep -q 'FATAL:' "$TARGET"; then
    echo " [PASS] Build-tree symlink assertion present in snapcraft.yaml"
  else
    echo " [FAIL] Missing assertion against build-tree symlinks in snapcraft.yaml"
    ERRORS=$((ERRORS + 1))
  fi

  # Check 3: Confinement check
  if grep -q '^confinement: strict' "$TARGET"; then
    echo " [PASS] Strict confinement specified"
  else
    echo " [WARN] Non-strict confinement detected"
  fi

  # Check 4: System usernames
  if grep -q 'snap_daemon:' "$TARGET"; then
    echo " [PASS] snap_daemon system username configured"
  else
    echo " [WARN] Missing snap_daemon system username"
  fi

  # Check 5: MariaDB wrapper isolates from host /etc/mysql. --no-defaults is
  # only honoured as the FIRST argument, so check position per invocation (a
  # grep count would also count comments).
  SNAP_LOCAL="$(dirname "$TARGET")/local"
  MARIADB_WRAPPER="$SNAP_LOCAL/bin/mariadb-wrapper"
  if [ -f "$MARIADB_WRAPPER" ]; then
    if MDB_OUT="$(python3 -B "$SCRIPT_DIR/check-mariadb-no-defaults.py" --min 5 "$MARIADB_WRAPPER" 2>&1)"; then
      echo " [PASS] mariadb-wrapper passes --no-defaults first on every MariaDB invocation"
    else
      echo " [FAIL] mariadb-wrapper does not isolate MariaDB from host /etc/mysql:"
      printf '%s\n' "$MDB_OUT" | sed 's/^/        /'
      ERRORS=$((ERRORS + 1))
    fi
  else
    echo " [FAIL] $MARIADB_WRAPPER not found"
    ERRORS=$((ERRORS + 1))
  fi

  # Check 6: psutil confinement shim (issue #3) is wired up and shipped. It
  # lives outside apps/frappe so the frappe git tree stays clean.
  PYTHONPATH_LINE="$(grep -E '^[[:space:]]*PYTHONPATH:' "$TARGET" | head -1 | sed -E 's/^[[:space:]]*PYTHONPATH:[[:space:]]*//')"
  if [ "${PYTHONPATH_LINE%%:*}" = '$SNAP/lib/python' ]; then
    echo " [PASS] \$SNAP/lib/python is first on PYTHONPATH"
  else
    echo " [FAIL] \$SNAP/lib/python must be the FIRST PYTHONPATH entry (got: ${PYTHONPATH_LINE:-none})"
    ERRORS=$((ERRORS + 1))
  fi
  for f in lib/python/sitecustomize.py lib/python/_vybench_snap_shim.py lib/vybench/revert_frappe_low_prio_patch.py; do
    if [ -f "$SNAP_LOCAL/$f" ]; then
      echo " [PASS] snap/local/$f present"
    else
      echo " [FAIL] snap/local/$f missing"
      ERRORS=$((ERRORS + 1))
    fi
  done
  if grep -qF '__import__("_vybench_snap_shim")' "$TARGET"; then
    echo " [PASS] build-time _vybench_snap.pth imports the shim"
  else
    echo " [FAIL] snapcraft.yaml does not write the shim import line into _vybench_snap.pth"
    ERRORS=$((ERRORS + 1))
  fi

  if grep -qw 'wrap_try' "$SNAP_LOCAL/bin/snap-common.sh" 2>/dev/null; then
    echo " [FAIL] snap-common.sh still mutates apps/frappe/frappe/commands/__init__.py in place"
    ERRORS=$((ERRORS + 1))
  else
    echo " [PASS] snap-common.sh leaves apps/frappe git working tree clean"
  fi

  echo ""
  if [ $ERRORS -eq 0 ]; then
    echo "==> SUCCESS: Static snapcraft.yaml validation passed!"
    exit 0
  else
    echo "==> ERROR: $ERRORS issue(s) found in snapcraft.yaml"
    exit 1
  fi
fi

# Directory inspection checks (e.g. staged part or extracted snap)
if [ -d "$TARGET" ]; then
  echo "--- Inspecting directory tree at $TARGET ---"

  # Check 1: External symlinks pointing to build tree or outside snap
  echo "Checking for external/build-tree absolute symlinks..."
  BAD_LINKS="$(find "$TARGET" -type l \( -lname "*/root/parts/*" -o -lname "*/build/*" -o -lname "/tmp/*" \) 2>/dev/null || true)"
  if [ -n "$BAD_LINKS" ]; then
    echo " [FAIL] Found external/build-tree symlinks:"
    echo "$BAD_LINKS"
    ERRORS=$((ERRORS + 1))
  else
    echo " [PASS] No external/build-tree symlinks found"
  fi

  # Check 2: Dangling node_modules symlinks under apps/
  echo "Checking for leftover node_modules symlinks..."
  NODE_LINKS="$(find "$TARGET" -type l -name "node_modules" 2>/dev/null || true)"
  if [ -n "$NODE_LINKS" ]; then
    echo " [FAIL] Found leftover node_modules symlinks under payload:"
    echo "$NODE_LINKS"
    ERRORS=$((ERRORS + 1))
  else
    echo " [PASS] No leftover node_modules symlinks found"
  fi

  # Check 3: Shebang lines in virtualenv executables
  if [ -d "$TARGET/opt/frappe-bench/env/bin" ]; then
    echo "Checking shebang lines in opt/frappe-bench/env/bin..."
    BAD_SHEBANGS="$(grep -rn '^#!/.*root/parts' "$TARGET/opt/frappe-bench/env/bin/" 2>/dev/null || true)"
    if [ -n "$BAD_SHEBANGS" ]; then
      echo " [FAIL] Found build-path shebangs in virtualenv:"
      echo "$BAD_SHEBANGS"
      ERRORS=$((ERRORS + 1))
    else
      echo " [PASS] Shebang lines are clean"
    fi
  fi

  # Check 4: pyvenv.cfg validation
  PYVENV="$TARGET/opt/frappe-bench/env/pyvenv.cfg"
  if [ -f "$PYVENV" ]; then
    echo "Checking pyvenv.cfg..."
    if grep -q '/root/parts' "$PYVENV"; then
      echo " [FAIL] pyvenv.cfg contains build host path (/root/parts):"
      cat "$PYVENV"
      ERRORS=$((ERRORS + 1))
    else
      echo " [PASS] pyvenv.cfg paths are valid"
    fi
  fi

  # Check 5: Primed/extracted snap ships the runtime shims (only meaningful
  # where the wrappers part is present, i.e. prime/ or a built .snap -- not a
  # single part's install dir).
  if [ -f "$TARGET/bin/mariadb-wrapper" ]; then
    for f in lib/python/sitecustomize.py lib/python/_vybench_snap_shim.py lib/vybench/revert_frappe_low_prio_patch.py; do
      if [ -f "$TARGET/$f" ]; then
        echo " [PASS] $f present in snap payload"
      else
        echo " [FAIL] Missing $f in snap payload"
        ERRORS=$((ERRORS + 1))
      fi
    done
    if MDB_OUT="$(python3 -B "$SCRIPT_DIR/check-mariadb-no-defaults.py" --min 5 "$TARGET/bin/mariadb-wrapper" 2>&1)"; then
      echo " [PASS] shipped mariadb-wrapper passes --no-defaults first everywhere"
    else
      echo " [FAIL] shipped mariadb-wrapper does not isolate from host /etc/mysql:"
      printf '%s\n' "$MDB_OUT" | sed 's/^/        /'
      ERRORS=$((ERRORS + 1))
    fi
  fi

  # Check 6: the venv .pth loads the shim even without PYTHONPATH.
  SNAP_PTH="$TARGET/opt/frappe-bench/env/lib/python3.14/site-packages/_vybench_snap.pth"
  if [ -d "$(dirname "$SNAP_PTH")" ]; then
    if [ -f "$SNAP_PTH" ] && grep -qx '/snap/vybench/current/lib/python' "$SNAP_PTH" \
         && grep -qxF 'import importlib.util as _u; _u.find_spec("_vybench_snap_shim") and __import__("_vybench_snap_shim")' "$SNAP_PTH"; then
      echo " [PASS] _vybench_snap.pth adds lib/python and imports the shim"
    else
      echo " [FAIL] _vybench_snap.pth missing or incomplete:"
      sed 's/^/        /' "$SNAP_PTH" 2>/dev/null || echo "        (file not found)"
      ERRORS=$((ERRORS + 1))
    fi
  fi

  # Check 7: no stdlib sitecustomize.py (deadsnakes' apport hook) ships. The
  # shim no longer depends on this, but snapcraft.yaml removes it on purpose.
  if [ -f "$TARGET/usr/lib/python3.14/sitecustomize.py" ]; then
    echo " [WARN] usr/lib/python3.14/sitecustomize.py is present (expected snapcraft.yaml to remove it)"
  fi

  echo ""
  if [ $ERRORS -eq 0 ]; then
    echo "==> SUCCESS: Snap payload validation passed!"
    exit 0
  else
    echo "==> ERROR: $ERRORS issue(s) found in snap payload"
    exit 1
  fi
fi

echo "FATAL: Could not validate target '$TARGET'" >&2
exit 1
