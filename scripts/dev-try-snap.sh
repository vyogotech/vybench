#!/usr/bin/env bash
# Fast (~15s) snap iteration loop using `snap try` (no squashfs packing, no
# bench init, no yarn). Unpacks a previously built .snap once, overlays the
# current working tree's wrappers, hooks, Python shims, and (if `go` is
# installed) freshly built vybench-tui, then mounts it live under full strict
# confinement via `sudo snap try`.
#
# Use this after ONE real `snapcraft pack` whenever you edit:
#   - snap/local/bin/*, snap/local/lib/*, snap/local/config/*
#   - snap/hooks/*
#   - tui/** (rebuilt automatically unless --skip-tui)
#
# If you change stage-packages, frappe-bench, or apps:/plugs: in
# snap/snapcraft.yaml, run a real incremental `snapcraft pack --use-lxd`.
#
# Usage:
#   scripts/dev-try-snap.sh [path/to/vybench_*.snap] [--dir DIR] [--skip-tui] [--dry-run]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

SNAP_FILE=""
TRY_DIR="/tmp/vybench-snap-try"
SKIP_TUI=0
DRY_RUN=0
REPACK_OUT=""

usage() {
  cat <<'EOF'
Usage: scripts/dev-try-snap.sh [SNAP_FILE] [options]

  SNAP_FILE        Existing .snap to unpack (default: first dist/*.snap or ./*.snap;
                   optional if --dir is already unpacked)
  --dir DIR        Directory to unpack and mount (default: /tmp/vybench-snap-try)
  --repack [OUT]   Repack the overlaid snap (LZO) into OUT (default: SNAP_FILE)
                   instead of mounting with 'snap try' -- ideal before running
                   scripts/test-snap-package.sh
  --skip-tui       Do not rebuild tui/ into bin/vybench-tui
  --dry-run        Print actions without modifying files or calling snap try
  -h, --help       Show this help
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --dir)      TRY_DIR="$2"; shift ;;
    --dir=*)    TRY_DIR="${1#*=}" ;;
    --repack)
      if [ $# -ge 2 ] && [ "${2#-}" = "$2" ]; then
        REPACK_OUT="$2"; shift
      else
        REPACK_OUT="__INPLACE__"
      fi
      ;;
    --repack=*) REPACK_OUT="${1#*=}" ;;
    --skip-tui) SKIP_TUI=1 ;;
    --dry-run)  DRY_RUN=1 ;;
    -h|--help)  usage; exit 0 ;;
    -*)         echo "error: unknown option: $1" >&2; exit 1 ;;
    *)          SNAP_FILE="$1" ;;
  esac
  shift
done

run() {
  if [ "$DRY_RUN" = 1 ]; then
    printf '+ %s\n' "$*"
    return 0
  fi
  "$@"
}

if [ ! -f "$TRY_DIR/meta/snap.yaml" ]; then
  if [ -z "$SNAP_FILE" ]; then
    SNAP_FILE="$(find "$ROOT/dist" "$ROOT" -maxdepth 1 -name 'vybench*.snap' 2>/dev/null | head -n 1 || true)"
  fi
  if [ -z "$SNAP_FILE" ] || [ ! -f "$SNAP_FILE" ]; then
    echo "error: no .snap file found (pass SNAP_FILE or build once with 'make snap')" >&2
    exit 1
  fi
  command -v unsquashfs >/dev/null 2>&1 || { echo "error: unsquashfs not found (sudo apt install squashfs-tools)" >&2; exit 1; }
  echo "==> Unpacking $SNAP_FILE into $TRY_DIR (one-time)..."
  run rm -rf "$TRY_DIR"
  run unsquashfs -d "$TRY_DIR" "$SNAP_FILE"
else
  echo "==> Reusing unpacked snap at $TRY_DIR"
fi

echo "==> Overlaying snap/local/* and snap/hooks/*..."
run mkdir -p "$TRY_DIR/bin" "$TRY_DIR/lib" "$TRY_DIR/config" "$TRY_DIR/meta/hooks"
if [ "$DRY_RUN" = 0 ]; then
  cp -a "$ROOT"/snap/local/bin/. "$TRY_DIR/bin/"
  cp -a "$ROOT"/snap/local/lib/. "$TRY_DIR/lib/"
  cp -a "$ROOT"/snap/local/config/. "$TRY_DIR/config/"
  cp -a "$ROOT"/snap/hooks/. "$TRY_DIR/meta/hooks/"
  find "$TRY_DIR/lib" -name '__pycache__' -exec rm -rf {} + 2>/dev/null || true
  find "$TRY_DIR/lib" -name '*.pyc' -delete 2>/dev/null || true
  find "$TRY_DIR/bin" "$TRY_DIR/meta/hooks" -maxdepth 1 -type f -exec chmod 0755 {} +
  find "$TRY_DIR/lib" ! -type l -exec chmod a+rX {} +
  ln -sfn ../usr/bin/busybox "$TRY_DIR/bin/tar"
  ln -sfn mariadb "$TRY_DIR/bin/mysql"
  ln -sfn mariadb-dump "$TRY_DIR/bin/mysqldump"
  rm -f "$TRY_DIR/bin/postgres-wrapper"
else
  printf '+ overlay snap/local/{bin,lib,config} and snap/hooks into %s\n' "$TRY_DIR"
fi

if [ "$SKIP_TUI" = 0 ] && command -v go >/dev/null 2>&1; then
  echo "==> Rebuilding vybench-tui..."
  if [ "$DRY_RUN" = 0 ]; then
    (cd "$ROOT/tui" && CGO_ENABLED=0 go build -trimpath -ldflags "-s -w -X main.version=dev-try" -o "$TRY_DIR/bin/vybench-tui" .)
    chmod 0755 "$TRY_DIR/bin/vybench-tui"
  else
    printf '+ go build -> %s/bin/vybench-tui\n' "$TRY_DIR"
  fi
fi

if [ -n "$REPACK_OUT" ]; then
  if [ "$REPACK_OUT" = "__INPLACE__" ]; then
    if [ -z "$SNAP_FILE" ]; then
      SNAP_FILE="$(find "$ROOT/dist" "$ROOT" -maxdepth 1 -name 'vybench*.snap' 2>/dev/null | head -n 1 || true)"
    fi
    [ -n "$SNAP_FILE" ] || { echo "error: no target .snap path known for --repack" >&2; exit 1; }
    REPACK_OUT="$SNAP_FILE"
  fi
  OUT_DIR="$(cd "$(dirname "$REPACK_OUT")" && pwd)"
  OUT_BASE="$(basename "$REPACK_OUT")"
  TMP_BASE=".${OUT_BASE}.repack.$$"
  echo "==> Repacking $TRY_DIR -> $OUT_DIR/$OUT_BASE (compression: lzo)..."
  run snap pack --compression=lzo --filename="$TMP_BASE" "$TRY_DIR" "$OUT_DIR"
  run mv -f "$OUT_DIR/$TMP_BASE" "$OUT_DIR/$OUT_BASE"
  echo "==> Repacked: $OUT_DIR/$OUT_BASE"
  exit 0
fi

echo "==> Mounting live snap with 'sudo snap try $TRY_DIR'..."
run sudo snap try "$TRY_DIR"
echo "==> Live! Restart a changed service with: sudo snap restart vybench.<service>"
