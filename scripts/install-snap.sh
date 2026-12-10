#!/bin/sh
# One-shot installer for the vybench snap.
#
#   curl -fsSL https://raw.githubusercontent.com/vyogotech/vybench/main/scripts/install-snap.sh | sh
#   curl -fsSL https://raw.githubusercontent.com/vyogotech/vybench/main/scripts/install-snap.sh | sh -s -- --dev
#
# `snap install vybench` alone gives a working server, but a developer still has
# to do three host-side steps by hand. None of them can live in a snap hook:
#
#   1. `snap alias vybench.bench bench`  -- hooks have no way to create aliases;
#      only store-granted auto-aliases or root on the host can.
#   2. `usermod -aG snap_daemon $USER`   -- a strictly confined hook cannot write
#      /etc/group, and it does not know which human ran the install anyway.
#   3. `snap set vybench mode=developer` -- possible from a hook, but making it
#      the default would change behaviour for every production install.
#
# This script runs on the host, outside confinement, so it can do all three.
# It is POSIX sh (so `curl | sh` works with dash) and idempotent: every step
# checks the current state first, so re-running it is safe.
set -eu

SNAP_NAME="vybench"
DAEMON_GROUP="snap_daemon"
CHANNEL="stable"
SNAP_FILE=""
TARGET_USER=""
DO_ALIAS=1
DO_GROUP=1
DEV_MODE=0
DRY_RUN=0
NEED_RELOGIN=0
MARIADB_PROVIDER=""
DB_HOST=""
DB_PORT=""
REDIS_PROVIDER=""
REDIS_URL=""

usage() {
  cat <<EOF
Install the $SNAP_NAME snap and set it up for day-to-day use.

Usage: install-snap.sh [options]

  --dev, --developer   also switch to developer mode (writable apps/ and env/,
                       ~1 GB copied out of the snap) for get-app/new-app/build
  --channel CHANNEL    snap channel to install from (default: stable)
  --snap-file PATH     install a locally built .snap (--dangerous) instead
  --user NAME          user to add to the '$DAEMON_GROUP' group
                       (default: the invoking user, or \$SUDO_USER under sudo)
  --no-alias           do not create the bench / fpm / vybench-tui aliases
  --no-group           do not add the user to the '$DAEMON_GROUP' group
  --dry-run            print what would be done, change nothing
  -h, --help           show this help

Datastores (each can be changed later with 'sudo snap set $SNAP_NAME ...'):
  --mariadb PROVIDER   bundled (default) | external | none
  --db-host HOST       external MariaDB host (implies --mariadb external)
  --db-port PORT       external MariaDB port (default 3306)
  --redis PROVIDER     bundled (default) | external | none
  --redis-url URL      external Redis, e.g. redis://cache.lan:6379
                       (implies --redis external)
  --no-mariadb         same as --mariadb none
  --no-redis           same as --redis none

  'external' without a host/URL means a server on this machine on the standard
  port (MariaDB 3306, Redis 6379). With 'none' the web/worker services stay off
  until one is added.
EOF
}

say()  { printf '==> %s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die()  { printf 'error: %s\n' "$*" >&2; exit 1; }

# Execute, or just print under --dry-run.
run() {
  if [ "$DRY_RUN" = 1 ]; then
    printf '+ %s\n' "$*"
    return 0
  fi
  "$@"
}

# Execute with root privileges: directly when already root, else through sudo.
asroot() {
  if [ "$(id -u)" = "0" ]; then
    run "$@"
  else
    run sudo "$@"
  fi
}

# Is $2 one of the whitespace-separated words in $1?
has_word() {
  case " $1 " in
    *" $2 "*) return 0 ;;
  esac
  return 1
}

group_exists() {
  getent group "$1" >/dev/null 2>&1 || grep -q "^$1:" /etc/group 2>/dev/null
}

need_value() {
  [ $# -ge 2 ] && [ -n "$2" ] || die "$1 needs a value (see --help)"
}

while [ $# -gt 0 ]; do
  case "$1" in
    --dev|--developer) DEV_MODE=1 ;;
    --channel)         need_value "$@"; CHANNEL="$2"; shift ;;
    --channel=*)       CHANNEL="${1#*=}" ;;
    --snap-file)       need_value "$@"; SNAP_FILE="$2"; shift ;;
    --snap-file=*)     SNAP_FILE="${1#*=}" ;;
    --user)            need_value "$@"; TARGET_USER="$2"; shift ;;
    --user=*)          TARGET_USER="${1#*=}" ;;
    --no-alias)        DO_ALIAS=0 ;;
    --no-group)        DO_GROUP=0 ;;
    --dry-run)         DRY_RUN=1 ;;
    --mariadb)         need_value "$@"; MARIADB_PROVIDER="$2"; shift ;;
    --mariadb=*)       MARIADB_PROVIDER="${1#*=}" ;;
    --no-mariadb)      MARIADB_PROVIDER="none" ;;
    --db-host)         need_value "$@"; DB_HOST="$2"; shift ;;
    --db-host=*)       DB_HOST="${1#*=}" ;;
    --db-port)         need_value "$@"; DB_PORT="$2"; shift ;;
    --db-port=*)       DB_PORT="${1#*=}" ;;
    --redis)           need_value "$@"; REDIS_PROVIDER="$2"; shift ;;
    --redis=*)         REDIS_PROVIDER="${1#*=}" ;;
    --no-redis)        REDIS_PROVIDER="none" ;;
    --redis-url)       need_value "$@"; REDIS_URL="$2"; shift ;;
    --redis-url=*)     REDIS_URL="${1#*=}" ;;
    -h|--help)         usage; exit 0 ;;
    *)                 die "unknown option: $1 (see --help)" ;;
  esac
  shift
done

# A host or URL implies an external server.
if [ -n "$DB_HOST$DB_PORT" ]; then
  [ -z "$MARIADB_PROVIDER" ] || [ "$MARIADB_PROVIDER" = "external" ] || die "--db-host/--db-port need --mariadb external, not '$MARIADB_PROVIDER'"
  MARIADB_PROVIDER="external"
fi
if [ -n "$REDIS_URL" ]; then
  [ -z "$REDIS_PROVIDER" ] || [ "$REDIS_PROVIDER" = "external" ] || die "--redis-url needs --redis external, not '$REDIS_PROVIDER'"
  REDIS_PROVIDER="external"
fi
for pair in "mariadb:$MARIADB_PROVIDER" "redis:$REDIS_PROVIDER"; do
  case "${pair#*:}" in
    ""|bundled|external|none) ;;
    *) die "invalid --${pair%%:*} '${pair#*:}': expected bundled, external or none" ;;
  esac
done
# These become `snap set key=value` words; the configure hook validates them
# properly, this only keeps them from being split.
for v in "$DB_HOST" "$DB_PORT" "$REDIS_URL"; do
  case "$v" in *[[:space:]]*) die "invalid value '$v': must not contain spaces" ;; esac
done

# ---------------------------------------------------------------- preflight --
[ "$(uname -s)" = "Linux" ] || die "the $SNAP_NAME snap is Linux-only. On macOS: brew tap vyogotech/tap && brew install vybench"

if ! command -v snap >/dev/null 2>&1; then
  cat >&2 <<'EOF'
error: snapd is not installed. Install it first, then re-run this script:

  Ubuntu          preinstalled (sudo apt install snapd if removed)
  Debian          sudo apt install snapd
  Fedora          sudo dnf install snapd && sudo ln -s /var/lib/snapd/snap /snap
  Arch            see https://snapcraft.io/docs/installing-snap-on-arch-linux
  Other           https://snapcraft.io/docs/installing-snapd

A fresh snapd install may need a log out / log in before /snap/bin is on PATH.
EOF
  exit 1
fi

if [ "$(id -u)" != "0" ] && ! command -v sudo >/dev/null 2>&1; then
  die "this script needs root for 'snap install'. Re-run as root, or install sudo."
fi

if [ -z "$TARGET_USER" ]; then
  if [ "$(id -u)" = "0" ]; then
    TARGET_USER="${SUDO_USER:-}"
  else
    TARGET_USER="$(id -un)"
  fi
fi
if [ "$DO_GROUP" = 1 ] && { [ -z "$TARGET_USER" ] || [ "$TARGET_USER" = "root" ]; }; then
  warn "running as root without sudo: no user to add to '$DAEMON_GROUP' (pass --user NAME)"
  DO_GROUP=0
fi
if [ "$DO_GROUP" = 1 ] && ! id "$TARGET_USER" >/dev/null 2>&1; then
  die "user '$TARGET_USER' does not exist"
fi

# ------------------------------------------------------------------ install --
FRESH_INSTALL=0
if snap list "$SNAP_NAME" >/dev/null 2>&1; then WAS_INSTALLED=1; else WAS_INSTALLED=0; fi
if [ -n "$SNAP_FILE" ]; then
  [ -f "$SNAP_FILE" ] || die "snap file not found: $SNAP_FILE"
  say "Installing $SNAP_NAME from $SNAP_FILE"
  asroot snap install --dangerous "$SNAP_FILE"
  [ "$WAS_INSTALLED" = 1 ] || FRESH_INSTALL=1
elif [ "$WAS_INSTALLED" = 1 ]; then
  say "$SNAP_NAME is already installed; leaving it as is (use 'sudo snap refresh $SNAP_NAME' to upgrade)"
else
  say "Installing $SNAP_NAME from the '$CHANNEL' channel"
  asroot snap install "$SNAP_NAME" --channel="$CHANNEL"
  FRESH_INSTALL=1
fi

# --------------------------------------------------------------- datastores --
# `snap install` cannot take options, so these are applied straight after it.
# Only what was asked for is set: re-running without these flags leaves an
# existing install's datastore settings alone.
SET_ARGS=""
[ -z "$MARIADB_PROVIDER" ] || SET_ARGS="$SET_ARGS mariadb.provider=$MARIADB_PROVIDER"
[ -z "$DB_HOST" ]          || SET_ARGS="$SET_ARGS mariadb.host=$DB_HOST"
[ -z "$DB_PORT" ]          || SET_ARGS="$SET_ARGS mariadb.port=$DB_PORT"
[ -z "$REDIS_PROVIDER" ]   || SET_ARGS="$SET_ARGS redis.provider=$REDIS_PROVIDER"
[ -z "$REDIS_URL" ]        || SET_ARGS="$SET_ARGS redis.url=$REDIS_URL"
if [ -n "$SET_ARGS" ]; then
  say "Configuring datastores:$SET_ARGS"
  # shellcheck disable=SC2086  # deliberate word splitting; values have no spaces
  asroot snap set "$SNAP_NAME" $SET_ARGS
  # On a fresh install the bundled server's first boot has already created an
  # (empty) datadir before the setting above could be applied. Nothing can be
  # in it yet, so remove it; snapd stopped the server when `snap set` returned.
  # An existing install is never purged here -- that is the user's call.
  if [ "$FRESH_INSTALL" = 1 ]; then
    for comp in mariadb:"$MARIADB_PROVIDER" redis:"$REDIS_PROVIDER"; do
      case "${comp#*:}" in
        external|none)
          if ! asroot snap set "$SNAP_NAME" "${comp%%:*}.purge=true"; then
            warn "could not remove the unused bundled ${comp%%:*} data; retry later with: sudo snap set $SNAP_NAME ${comp%%:*}.purge=true"
          fi ;;
      esac
    done
  fi
fi

# ------------------------------------------------------------------ aliases --
if [ "$DO_ALIAS" = 1 ]; then
  for pair in bench:bench fpm:fpm tui:vybench-tui; do
    app="${pair%%:*}"
    alias_name="${pair#*:}"
    current="$(snap aliases "$SNAP_NAME" 2>/dev/null | awk -v a="$alias_name" '$2 == a { print $1 }')"
    if [ "$current" = "$SNAP_NAME.$app" ]; then
      say "Alias '$alias_name' -> $SNAP_NAME.$app already set"
    else
      say "Aliasing $SNAP_NAME.$app as '$alias_name'"
      if ! asroot snap alias "$SNAP_NAME.$app" "$alias_name"; then
        warn "could not create alias '$alias_name' (another snap may own it); use '$SNAP_NAME.$app' instead"
        continue
      fi
    fi
    # An earlier pip/pipx install of frappe-bench (~/.local/bin, /usr/local/bin)
    # usually sits before /snap/bin on PATH and would silently win.
    if [ "$(id -u)" != "0" ]; then
      found="$(command -v "$alias_name" 2>/dev/null || true)"
      if [ -n "$found" ] && [ "$found" != "/snap/bin/$alias_name" ]; then
        warn "'$alias_name' on your PATH is $found, which shadows /snap/bin/$alias_name."
        warn "  remove it (e.g. 'pip uninstall frappe-bench' / 'pipx uninstall frappe-bench') or put /snap/bin earlier in PATH."
      fi
    fi
  done
fi

# -------------------------------------------------------------------- group --
if [ "$DO_GROUP" = 1 ]; then
  if ! group_exists "$DAEMON_GROUP"; then
    if [ "$DRY_RUN" = 1 ]; then
      printf '+ %s\n' "usermod -aG $DAEMON_GROUP $TARGET_USER   (group is created by the snap install)"
      NEED_RELOGIN=1
    else
      warn "group '$DAEMON_GROUP' does not exist yet (snapd creates it when $SNAP_NAME is installed); re-run this script"
    fi
  elif has_word "$(id -nG "$TARGET_USER" 2>/dev/null || true)" "$DAEMON_GROUP"; then
    say "$TARGET_USER is already in the '$DAEMON_GROUP' group"
  else
    say "Adding $TARGET_USER to the '$DAEMON_GROUP' group (bench access without sudo)"
    if command -v usermod >/dev/null 2>&1; then
      asroot usermod -aG "$DAEMON_GROUP" "$TARGET_USER"
    elif command -v gpasswd >/dev/null 2>&1; then
      asroot gpasswd -a "$TARGET_USER" "$DAEMON_GROUP"
    else
      die "neither usermod nor gpasswd is available to add $TARGET_USER to '$DAEMON_GROUP'"
    fi
    NEED_RELOGIN=1
  fi
  # Membership is fixed per login session: even an existing member needs a new
  # session if this one started before they were added.
  if [ "$TARGET_USER" = "$(id -un)" ] && ! has_word "$(id -nG)" "$DAEMON_GROUP"; then
    NEED_RELOGIN=1
  fi
fi

# ----------------------------------------------------------- developer mode --
MODE="$(snap get "$SNAP_NAME" mode 2>/dev/null || true)"
[ -n "$MODE" ] || MODE="production"
if [ "$DEV_MODE" = 1 ]; then
  if [ "$MODE" = "developer" ]; then
    say "Already in developer mode"
  else
    say "Switching to developer mode (copies apps/ and env/ out of the snap: ~1 GB, a minute or two)"
    asroot snap set "$SNAP_NAME" mode=developer
    MODE="developer"
  fi
fi

# ------------------------------------------------------------------ summary --
if [ "$DO_ALIAS" = 1 ]; then BENCH_CMD="bench"; else BENCH_CMD="$SNAP_NAME.bench"; fi

echo
if [ "$DRY_RUN" = 1 ]; then
  say "Dry run complete; nothing was changed."
else
  say "$SNAP_NAME is installed (mode: $MODE)."
fi
if [ "$NEED_RELOGIN" = 1 ]; then
  cat <<EOF

  IMPORTANT: group access applies to NEW login sessions only.
  Log out and back in, or in this terminal run:

      newgrp $DAEMON_GROUP

EOF
fi
MARIADB_NOW="$(snap get "$SNAP_NAME" mariadb.provider 2>/dev/null || true)"
REDIS_NOW="$(snap get "$SNAP_NAME" redis.provider 2>/dev/null || true)"
[ -n "$MARIADB_NOW" ] || MARIADB_NOW="${MARIADB_PROVIDER:-bundled}"
[ -n "$REDIS_NOW" ] || REDIS_NOW="${REDIS_PROVIDER:-bundled}"
cat <<EOF
  Datastores: MariaDB=$MARIADB_NOW  Redis=$REDIS_NOW   (change any time: sudo snap set $SNAP_NAME mariadb.provider=... redis.provider=...)

EOF
if [ "$MARIADB_NOW" = "none" ] || [ "$REDIS_NOW" = "none" ]; then
  cat <<EOF
  The web and worker services stay off until both are configured, e.g.:
      sudo snap set $SNAP_NAME mariadb.provider=bundled
      sudo snap set $SNAP_NAME mariadb.provider=external mariadb.host=db.lan
      sudo snap set $SNAP_NAME redis.provider=external redis.url=redis://cache.lan:6379
  (A PostgreSQL bench does not need MariaDB.)

EOF
fi
if [ "$MARIADB_NOW" = "external" ]; then
  cat <<EOF
  External MariaDB: pass its root credentials when creating a site, e.g.
      $BENCH_CMD new-site dev.localhost --admin-password admin --db-root-username root --db-root-password <pw>

EOF
fi
cat <<EOF
  Try:
      $BENCH_CMD new-site dev.localhost --admin-password admin
EOF
if [ "$MODE" = "developer" ]; then
  # Developer mode keeps the managed web tier off: the developer runs it.
  cat <<EOF
      $BENCH_CMD start                              # then open http://dev.localhost:8000
EOF
else
  cat <<EOF
      # then open http://dev.localhost:8000 (served by the snap's web service)
EOF
fi
if [ "$MODE" != "developer" ]; then
  cat <<EOF

  For app development (get-app, new-app, build, watch, pip):
      sudo snap set $SNAP_NAME mode=developer
EOF
fi
cat <<EOF

  Help:  $BENCH_CMD help     Docs: https://github.com/vyogotech/vybench/blob/main/docs/snap-install.md
EOF
