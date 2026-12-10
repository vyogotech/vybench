#!/bin/bash
# Shared bootstrap sourced by every vybench wrapper.
#
# snapd starts all services as root. Nothing in this snap is allowed to STAY
# root: each wrapper calls run_as_daemon, which drops to the snap_daemon system
# account (created by snapd via `system-usernames`) before exec'ing the real
# process. Dropping privileges also keeps bench happy -- bench refuses to run as
# root and its change_uid() would otherwise try to setuid to a `frappe` user that
# does not exist on the host.

DAEMON_USER=snap_daemon

SNAP_NAME="${SNAP_INSTANCE_NAME:-vybench}"

# $SNAP is revision-specific (/snap/vybench/x11). Anything persisted into
# $SNAP_COMMON and expected to survive a refresh must point at the revision
# -stable `current` symlink instead, or it dangles after the next upgrade.
SNAP_STABLE="/snap/$SNAP_NAME/current"

# Run a single command as snap_daemon if invoked by root, otherwise run directly.
# Used by hooks and helpers to inspect and modify files under $SNAP_COMMON/bench
# without hitting AppArmor dac_override denials (since root lacks
# CAP_DAC_OVERRIDE in strict snaps, plain `[ -d ... ]` on 0770 snap_daemon dirs
# silently fails with EACCES and reads as "does not exist").
#
# cd to $SNAP_COMMON (created by snapd itself, always 0755 root:root) before
# dropping privileges: commands like `find` chdir() back to their starting
# directory internally even on absolute paths, so starting in root-only /root
# would fail with EACCES before executing. Pass only absolute paths here.
as_daemon() {
  if [ "$(id -u)" = "0" ]; then
    (
      cd "${SNAP_COMMON:-/}" 2>/dev/null || cd /
      exec setpriv --reuid="$DAEMON_USER" --regid="$DAEMON_USER" --clear-groups "$@"
    )
  else
    "$@"
  fi
}
daemon_test() { as_daemon test "$@"; }

# Where the live apps/ and env/ actually are.
#
# Production keeps them as symlinks into the read-only squashfs: immutable, and
# `snap revert` rolls them back atomically. A developer install materialises them
# into $SNAP_COMMON (see materialise_bench) so that get-app / new-app / source
# edits / pip install / bench build all work like a normal bench. Detect which
# layout is in play rather than assuming, so both modes use one code path.
#
# LIVE_BENCH is the writable bench everything here operates on. It is resolved
# in the same order as the Homebrew wrapper and the Go CLI (BC-1):
# 1. VYBENCH_BENCH (or BENCH_ROOT): explicit override, e.g. from the TUI
# 2. the current directory, when it is a bench (sites/ and apps/)
# 3. the current-bench symlink (the multi-bench active bench)
# 4. $SNAP_COMMON/bench (the single bench of a pre-multi-bench install)
if [ -n "${VYBENCH_BENCH:-}" ]; then
  LIVE_BENCH="$VYBENCH_BENCH"
elif [ -n "${BENCH_ROOT:-}" ] && [ "$BENCH_ROOT" != "$SNAP/opt/frappe-bench" ]; then
  LIVE_BENCH="$BENCH_ROOT"
elif _vb_cwd="$(pwd -P 2>/dev/null || true)" && [ -n "$_vb_cwd" ] && daemon_test -d "$_vb_cwd/sites" && daemon_test -d "$_vb_cwd/apps"; then
  LIVE_BENCH="$_vb_cwd"
elif [ -L "${SNAP_COMMON:-}/current-bench" ]; then
  LIVE_BENCH="$(readlink -f "${SNAP_COMMON:-}/current-bench")"
else
  LIVE_BENCH="${SNAP_COMMON:-}/bench"
fi
unset _vb_cwd
export LIVE_BENCH

# A bench whose env/ is a real directory (materialised, or built by
# `bench init` for another Frappe release) runs its own interpreter; one that
# still links the squashfs, or has not been bootstrapped yet, runs the payload's.
if daemon_test -d "$LIVE_BENCH/env" && ! daemon_test -L "$LIVE_BENCH/env"; then
  BENCH_ROOT="$LIVE_BENCH"                # materialised, writable
else
  BENCH_ROOT="$SNAP/opt/frappe-bench"     # squashfs, read-only
fi
BENCH_PY="$BENCH_ROOT/env/bin/python3.14"
daemon_test -x "$BENCH_PY" || BENCH_PY="$BENCH_ROOT/env/bin/python3"
daemon_test -x "$BENCH_PY" || BENCH_PY="$SNAP/opt/frappe-bench/env/bin/python3.14"
BENCH_CLI="$BENCH_ROOT/env/bin/bench"
daemon_test -f "$BENCH_CLI" || BENCH_CLI="$SNAP/opt/frappe-bench/env/bin/bench"
export BENCH_CLI

# $SNAP/bin first (busybox tar, node/yarn, isolated mariadb/mariadb-dump client
# wrappers), then the active bench's venv ($BENCH_ROOT/env/bin: python3=3.14,
# pip, bench, honcho, uv) BEFORE $SNAP/usr/bin (where apt's python3=3.12 lives).
export PATH="$SNAP/bin:$BENCH_ROOT/env/bin:$SNAP/usr/sbin:$SNAP/usr/bin:$SNAP/sbin${PATH:+:$PATH}"
export LD_LIBRARY_PATH="$SNAP/usr/lib/x86_64-linux-gnu:$SNAP/usr/lib/aarch64-linux-gnu:$SNAP/usr/lib:$SNAP/lib/x86_64-linux-gnu:$SNAP/lib/aarch64-linux-gnu:$SNAP/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
# libmagic's compiled-in database path is /usr/lib/file/magic.mgc, and inside the
# snap /usr is the base's, which has no such file -- so the file(1) staged above
# would fail with "cannot open magic file". `bench restore` calls file(1) on
# every backup it restores. Guarded so a build without it is left alone.
[ -f "$SNAP/usr/lib/file/magic.mgc" ] && export MAGIC="$SNAP/usr/lib/file/magic.mgc"
# Only $SNAP/lib/python belongs in PYTHONPATH: it carries only sitecustomize.py
# and _vybench_snap_shim.py (the psutil confinement shim). Every bench's own
# venv (pyvenv.cfg + site-packages/*.pth) resolves its own frappe/apps cleanly;
# putting apps/frappe or site-packages in PYTHONPATH shadows stdlib and leaks
# one bench's Frappe into `bench init` and multi-version benches.
# Keep in sync with snap/snapcraft.yaml.
export PYTHONPATH="$SNAP/lib/python"

# Compiler / pkg-config / uv defaults so `bench get-app`, `bench pip install`,
# and `bench init` can build C extensions (mysqlclient, etc.) inside strict
# confinement and pin new venvs to the revision-stable Python 3.14 symlink.
[ -x "$SNAP_STABLE/usr/bin/python3.14" ] && export UV_PYTHON="${UV_PYTHON:-$SNAP_STABLE/usr/bin/python3.14}"
export UV_LINK_MODE="${UV_LINK_MODE:-copy}"
export PKG_CONFIG_PATH="$SNAP/usr/lib/x86_64-linux-gnu/pkgconfig:$SNAP/usr/lib/aarch64-linux-gnu/pkgconfig:$SNAP/usr/lib/pkgconfig:$SNAP/usr/share/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"
export MYSQLCLIENT_CFLAGS="-I$SNAP/usr/include/mariadb -I$SNAP/usr/include/mariadb/mysql"
export MYSQLCLIENT_LDFLAGS="-L$SNAP/usr/lib/x86_64-linux-gnu -L$SNAP/usr/lib/aarch64-linux-gnu -lmariadb"
[ -x "$SNAP/usr/bin/mariadb_config" ] && export MYSQL_CONFIG="$SNAP/usr/bin/mariadb_config"
export CPATH="$SNAP/usr/include/python3.14:$SNAP/usr/include/x86_64-linux-gnu/python3.14:$SNAP/usr/include/aarch64-linux-gnu/python3.14:$SNAP/usr/include/x86_64-linux-gnu:$SNAP/usr/include/aarch64-linux-gnu:$SNAP/usr/include${CPATH:+:$CPATH}"
export LIBRARY_PATH="$SNAP/usr/lib/x86_64-linux-gnu:$SNAP/usr/lib/aarch64-linux-gnu:$SNAP/usr/lib${LIBRARY_PATH:+:$LIBRARY_PATH}"

# The socket lives OUTSIDE the data directory on purpose. The datadir holds the
# actual database files and stays private to snap_daemon (0770); the socket
# directory is world-traversable so any local user can connect without being
# added to a group. Connecting is not authorisation -- MariaDB still demands the
# generated root password -- so an open socket costs nothing.
# MYSQL_UNIX_PORT doubles as `bench new-site`'s --db-socket envvar fallback
# (frappe's new-site click option declares envvar="MYSQL_UNIX_PORT"). Exporting
# it unconditionally leaks vybench's MariaDB socket into a bench whose db_type
# is postgres (talking to an external server over TCP): libpq then dials
# "<mariadb-socket>/.s.PGSQL.<port>", which is not a directory. Check the
# active bench's own config and explicitly unset it for postgres benches.
_vb_active_db_type() {
  local cfg="$LIVE_BENCH/sites/common_site_config.json"
  daemon_test -f "$cfg" || { echo mariadb; return; }
  daemon_test -x "$BENCH_PY" || { echo mariadb; return; }
  as_daemon "$BENCH_PY" -c 'import json,sys
try:
    with open(sys.argv[1]) as fh:
        print(json.load(fh).get("db_type") or "mariadb")
except Exception:
    print("mariadb")' "$cfg" 2>/dev/null
}
# Datastore components. MariaDB and Redis are each one of:
#   bundled   the snap's own server (the default, and the only behaviour before
#             these settings existed)
#   external  a server run elsewhere (host package, another machine, managed
#             service); the snap's own server stays off
#   none      not set up (skipped at install) or removed; the app tier that
#             depends on it stays off
# Set with `snap set vybench mariadb.provider=... redis.provider=...`. The
# configure hook validates the settings and is the ONLY writer of this file;
# everything else reads it, because a non-root `bench` cannot `snapctl get`.
# It is root-owned in $SNAP_COMMON (0755 root), so snap_daemon cannot alter it,
# and it is parsed key by key rather than sourced: no code runs from it.
DATASTORES_ENV="${SNAP_COMMON:-}/datastores.env"
BUNDLED_DB_SOCKET="${SNAP_COMMON:-}/run/mysql.sock"
BUNDLED_REDIS_URL="redis://127.0.0.1:6379"
load_datastores() {
  VYBENCH_MARIADB=bundled
  VYBENCH_REDIS=bundled
  VYBENCH_DB_HOST=""
  VYBENCH_DB_PORT=""
  VYBENCH_REDIS_CACHE_URL=""
  VYBENCH_REDIS_QUEUE_URL=""
  if [ -r "$DATASTORES_ENV" ]; then
    local _k _v
    while IFS='=' read -r _k _v || [ -n "$_k" ]; do
      case "$_k" in
        VYBENCH_MARIADB|VYBENCH_REDIS|VYBENCH_DB_HOST|VYBENCH_DB_PORT|VYBENCH_REDIS_CACHE_URL|VYBENCH_REDIS_QUEUE_URL)
          printf -v "$_k" '%s' "$_v" ;;
      esac
    done < "$DATASTORES_ENV"
  fi
  case "$VYBENCH_MARIADB" in bundled|external|none) ;; *) VYBENCH_MARIADB=bundled ;; esac
  case "$VYBENCH_REDIS" in bundled|external|none) ;; *) VYBENCH_REDIS=bundled ;; esac
  export VYBENCH_MARIADB VYBENCH_REDIS VYBENCH_DB_HOST VYBENCH_DB_PORT \
         VYBENCH_REDIS_CACHE_URL VYBENCH_REDIS_QUEUE_URL
}
load_datastores

# Export the bundled socket only when the bundled server is the one in use.
# frappe prefers db_socket over db_host whenever both are set
# (MariaDBDatabase.get_connection_settings), so leaking it into an external
# setup would silently put every new site on the local server instead.
_vb_set_mysql_unix_port() {
  case "$(_vb_active_db_type)" in
    postgres|sqlite) unset MYSQL_UNIX_PORT; return ;;
  esac
  if [ "$VYBENCH_MARIADB" = "bundled" ]; then
    export MYSQL_UNIX_PORT="$BUNDLED_DB_SOCKET"
  else
    unset MYSQL_UNIX_PORT
  fi
}
_vb_set_mysql_unix_port

# Bring a bench's common_site_config.json in line with the datastore settings.
#
# Applied once per settings change per bench: the settings are fingerprinted
# into the file (vybench_datastores), and nothing is rewritten while the
# fingerprint matches -- so a later hand edit (say, a Redis password added with
# `bench set-config -g redis_cache ...`) is left alone. A bench seen for the
# first time under the all-default settings is adopted as-is, so upgrading from
# a release without these settings never rewrites anyone's database config.
#
# Only db_* keys of MariaDB benches and the redis_* keys are touched;
# PostgreSQL / SQLite benches keep their own db_* keys.
sync_datastore_config() {
  local B="${1:-$LIVE_BENCH}"
  local cfg="$B/sites/common_site_config.json"
  local py="$SNAP/opt/frappe-bench/env/bin/python3.14"
  daemon_test -f "$cfg" || return 0
  daemon_test -x "$py" || py="$BENCH_PY"
  as_daemon "$py" - "$cfg" "$VYBENCH_MARIADB" "$VYBENCH_REDIS" \
    "$VYBENCH_DB_HOST" "$VYBENCH_DB_PORT" \
    "$VYBENCH_REDIS_CACHE_URL" "$VYBENCH_REDIS_QUEUE_URL" \
    "$BUNDLED_DB_SOCKET" "${SNAP_COMMON:-}/mariadb/root_password" \
    "$BUNDLED_REDIS_URL" <<'PYEOF' || true
import json, os, sys
(path, mariadb, redis, db_host, db_port, cache_url, queue_url,
 sock, pw_file, bundled_redis) = sys.argv[1:11]

with open(path) as fh:
    cfg = json.load(fh)
orig = dict(cfg)

fp = f"mariadb={mariadb};db={db_host}:{db_port};redis={redis};cache={cache_url};queue={queue_url}"
prev = cfg.get("vybench_datastores")
prev_mariadb = None
if prev:
    prev_mariadb = dict(p.split("=", 1) for p in prev.split(";") if "=" in p).get("mariadb")
default_fp = "mariadb=bundled;db=:;redis=bundled;cache=;queue="

try:
    with open(pw_file) as fh:
        bundled_pw = fh.read().strip() or None
except OSError:
    bundled_pw = None

is_mariadb = (cfg.get("db_type") or "mariadb") == "mariadb"

if prev != fp and not (prev is None and fp == default_fp):
    if is_mariadb:
        if mariadb == "bundled":
            cfg["db_host"] = "127.0.0.1"
            cfg["db_port"] = 3306
            cfg["db_socket"] = sock
            if prev_mariadb not in (None, "bundled"):
                if bundled_pw:
                    cfg["root_password"] = bundled_pw
                    cfg.setdefault("root_login", "root")
                else:
                    # Drop any external server password so the newly booted
                    # bundled server's password is picked up below.
                    cfg.pop("root_password", None)
        elif mariadb == "external":
            if cfg.get("db_socket") == sock:
                del cfg["db_socket"]
            cfg["db_host"] = db_host or "127.0.0.1"
            cfg["db_port"] = int(db_port) if db_port else 3306
            # The bundled server's root password is wrong for any other server;
            # leaving it makes `bench new-site` fail authentication instead of
            # asking for (or being given) the right one.
            if bundled_pw and cfg.get("root_password") == bundled_pw:
                del cfg["root_password"]
                if cfg.get("root_login") == "root":
                    del cfg["root_login"]
        elif mariadb == "none":
            if cfg.get("db_socket") == sock:
                del cfg["db_socket"]
            if bundled_pw and cfg.get("root_password") == bundled_pw:
                del cfg["root_password"]
                if cfg.get("root_login") == "root":
                    del cfg["root_login"]
    if redis == "bundled":
        for key in ("redis_cache", "redis_queue", "redis_socketio"):
            cfg[key] = bundled_redis
    elif redis == "external":
        cfg["redis_cache"] = cache_url or bundled_redis
        q = queue_url or bundled_redis
        cfg["redis_queue"] = q
        cfg["redis_socketio"] = q
    cfg["vybench_datastores"] = fp

# Invariants that hold even when the fingerprint has not changed:
# - when MariaDB is not bundled, never leave the bundled socket or bundled
#   password behind (e.g. from a first-boot race before mariadb stopped);
# - when MariaDB is bundled and (re)initialised after this bench was synced,
#   hand bench the generated password so `bench new-site` does not prompt.
if is_mariadb:
    if mariadb == "bundled":
        if bundled_pw and not cfg.get("root_password"):
            cfg["root_password"] = bundled_pw
        if bundled_pw and not cfg.get("root_login"):
            cfg["root_login"] = "root"
    else:
        if cfg.get("db_socket") == sock:
            del cfg["db_socket"]
        if bundled_pw and cfg.get("root_password") == bundled_pw:
            del cfg["root_password"]
            if cfg.get("root_login") == "root":
                del cfg["root_login"]

if cfg != orig:
    st = os.stat(path)
    if st.st_uid != os.geteuid():
        # Not ours (a snap_daemon group member running bench): rewrite in place.
        # os.replace would leave a file owned by this user's primary group,
        # which the snap_daemon services could then no longer read.
        with open(path, "r+") as fh:
            fh.seek(0)
            json.dump(cfg, fh, indent=1)
            fh.truncate()
    else:
        tmp = f"{path}.tmp.{os.getpid()}"
        try:
            with open(tmp, "w") as fh:
                json.dump(cfg, fh, indent=1)
            os.chmod(tmp, st.st_mode & 0o7777)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
PYEOF
}

# The bench baked into $SNAP has its own sites/common_site_config.json left over
# from `bench init`, carrying bench's DEFAULT ports (redis_queue 11000,
# redis_cache 13000) and frappe_user=frappe. frappe's node code resolves that
# file relative to __dirname, so socketio would read the build-time config and
# dial redis on 11000. Point every process at the live writable bench instead.
export FRAPPE_BENCH_ROOT="$LIVE_BENCH"

# Git refuses to touch a repository owned by a different UID ("detected dubious
# ownership"). The bench tree is owned by snap_daemon and shared with the
# developer through the group, so filesystem permissions are fine but git's check
# is stricter -- it wants an owner match. Without this, every git-backed bench
# command (update, switch-to-branch, get-app) fails on a developer install.
#
# Injected through the environment rather than by writing to the user's
# ~/.gitconfig: it applies only to git processes bench itself spawns, and leaves
# the developer's own git configuration untouched.
export GIT_CONFIG_COUNT=1
export GIT_CONFIG_KEY_0=safe.directory
export GIT_CONFIG_VALUE_0='*'
# snap_daemon (and AppArmor) cannot read the host's /etc/gitconfig. Without
# this, every `bench get-app` / `git clone` dies with:
#   warning: unable to access '/etc/gitconfig': Permission denied
#   fatal: unknown error occurred while reading the configuration files
export GIT_CONFIG_NOSYSTEM=1

# The tree is shared between the snap_daemon services and the host user who runs
# `vybench.bench`, and neither can chown the other's files.
#
# This mirrors the container image's approach (Containerfile: `chown -R 1001:0 .
# && chmod -R ug+rwX .`) -- shared through GROUP ownership, never world-writable.
# The container can safely use group 0 because the container is the security
# boundary; on a host, putting a human user in the root group is privilege
# escalation, so the shared group here is snap_daemon instead.
#
# 002 keeps new files group-writable and world-unreadable.
umask 002

# Set a mode, and the setgid bit, as two calls.
#
# snapd's seccomp policy denies any chmod whose mode carries S_ISGID:
#
#   ~chmod - |S_ISGID
#
# The whole syscall is refused with EPERM, so `chmod u+rwx,g+rwxs,o-rwx DIR`
# does not "apply what it can" -- it applies NOTHING, silently, because every
# caller here ends in `|| true`. Asking for the permission bits and the setgid
# bit separately means the part that can be set always is.
#
# The setgid call is expected to fail inside the snap and is kept only for an
# unconfined build. Measured on the appliance: mkdir(2) cannot set the bit
# either (the kernel masks a new directory's mode to S_IRWXUGO|S_ISVTX), so a
# directory inside a strict snap gets setgid only by inheriting it. That costs
# nothing here -- umask 002 above, plus a single service account, already keep
# new files group-writable.
share_mode() {
  local mode="$1"; shift
  chmod "$mode" "$@" 2>/dev/null || true
  chmod g+s "$@" 2>/dev/null || true
}

# Datastore directories. These belong to snap_daemon in BOTH modes, because
# mariadbd and redis always run as that account. The bench tree is deliberately
# not touched here -- see bootstrap_common.
bootstrap_datastores() {
  mkdir -p "${SNAP_COMMON:-}/mariadb" "${SNAP_COMMON:-}/redis" "${SNAP_COMMON:-}/run" 2>/dev/null || true

  if [ "$(id -u)" = "0" ]; then
    chown -h "$DAEMON_USER:$DAEMON_USER" \
      "${SNAP_COMMON:-}/mariadb" "${SNAP_COMMON:-}/redis" "${SNAP_COMMON:-}/run" 2>/dev/null || true
  fi

  # Database files stay private...
  share_mode u+rwx,g+rwx,o-rwx "${SNAP_COMMON:-}/mariadb" "${SNAP_COMMON:-}/redis"
  # ...but the socket directory is traversable, so `bench` works for any local
  # user with no group membership. Auth still gates actual database access.
  chmod 0755 "${SNAP_COMMON:-}/run" 2>/dev/null || true
}

# Create the writable runtime layout of $LIVE_BENCH and hand it to snap_daemon.
bootstrap_common() {
  bootstrap_datastores
  # Ensure $LIVE_BENCH exists and is owned/traversable by snap_daemon before
  # running any as_daemon checks or writes inside it.
  if [ ! -d "$LIVE_BENCH" ]; then
    mkdir -p "$LIVE_BENCH" 2>/dev/null || true
    if [ "$(id -u)" = "0" ]; then
      chown -h "$DAEMON_USER:$DAEMON_USER" "$LIVE_BENCH" 2>/dev/null || true
    fi
    as_daemon chmod u+rwx,g+rwx,o-rwx "$LIVE_BENCH" 2>/dev/null || true
  elif [ "$(id -u)" = "0" ] && [ "$(get_mode)" = "production" ]; then
    chown -h "$DAEMON_USER:$DAEMON_USER" "$LIVE_BENCH" 2>/dev/null || true
  fi

  # bench's is_bench_directory() requires ALL of paths_in_bench to exist:
  #   ("apps", "sites", "config", "logs", "config/pids")
  # Miss any one -- config/pids is the easy one to forget -- and bench decides it
  # is not in a bench, silently skips loading frappe's subcommands, and
  # `bench worker` dies with "No such command 'worker'".
  as_daemon mkdir -p "$LIVE_BENCH/logs" "$LIVE_BENCH/config/pids" \
            "$LIVE_BENCH/sites" 2>/dev/null || true

  # Link apps/ and env/ at the squashfs -- but ONLY while they are still missing
  # or links. Checking via daemon_test is essential: root in strict confinement
  # has no CAP_DAC_OVERRIDE, so `[ ! -e ]` on a 0770 snap_daemon dir fails with
  # EACCES and `ln -sfn` then creates apps/apps and env/env loops!
  local tree seed
  for tree in env apps; do
    if ! daemon_test -e "$LIVE_BENCH/$tree" || daemon_test -L "$LIVE_BENCH/$tree"; then
      as_daemon ln -sfn "$SNAP_STABLE/opt/frappe-bench/$tree" \
              "$LIVE_BENCH/$tree" 2>/dev/null || true
    fi
  done

  # Seed the writable sites/ directory from the bench baked into the snap. bench
  # discovers installed apps through sites/apps.txt; without it even
  # `bench worker` fails with "No such command 'worker'", because frappe's
  # subcommands are never loaded. assets/ is symlinked rather than copied: it is
  # large, read-only, and version-locked to this squashfs revision.
  for seed in apps.txt apps.json; do
    if ! daemon_test -f "$LIVE_BENCH/sites/$seed" && \
       [ -f "$SNAP/opt/frappe-bench/sites/$seed" ]; then
      as_daemon cp "$SNAP/opt/frappe-bench/sites/$seed" "$LIVE_BENCH/sites/$seed" 2>/dev/null || true
    fi
  done
  # Same guard as apps/env: leave a materialised (real) assets tree alone.
  if ! daemon_test -e "$LIVE_BENCH/sites/assets" || daemon_test -L "$LIVE_BENCH/sites/assets"; then
    as_daemon ln -sfn "$SNAP_STABLE/opt/frappe-bench/sites/assets" \
            "$LIVE_BENCH/sites/assets" 2>/dev/null || true
  fi

  # Seed from the static config shipped in the snap rather than generating JSON
  # here. The same file is baked over the bench's build-time config, so both
  # copies agree by construction.
  if ! daemon_test -f "$LIVE_BENCH/sites/common_site_config.json"; then
    as_daemon cp "$SNAP/config/common_site_config.json" \
       "$LIVE_BENCH/sites/common_site_config.json" 2>/dev/null || true
  fi

  # Shared-write surface between the snap_daemon services and the CLI user.
  # Deliberately scoped: apps/ and env/ are excluded because on a materialised
  # developer bench they are ~1GB and recursing them on every one of six daemon
  # starts is seconds of pointless I/O. materialise_bench fixes their modes once.
  local shared="$LIVE_BENCH/sites $LIVE_BENCH/config \
                $LIVE_BENCH/logs"

  # Claim the bench for snap_daemon in production (the managed app tier runs as
  # snap_daemon). Check/chmod through as_daemon because root lacks DAC override.
  if [ "$(id -u)" = "0" ] && [ "$(get_mode)" = "production" ]; then
    chown -h "$DAEMON_USER:$DAEMON_USER" "$LIVE_BENCH" 2>/dev/null || true
    # shellcheck disable=SC2086
    chown -hR "$DAEMON_USER:$DAEMON_USER" $shared 2>/dev/null || true
  fi

  # ug+rwX, not 777: owner and the snap_daemon group get access, everyone else
  # gets nothing. g+s on directories makes new files inherit the group, so files
  # created by the CLI user stay writable by the daemons and vice versa -- without
  # it the sharing silently decays as soon as either side writes something new.
  as_daemon chmod u+rwx,g+rwx,o-rwx "$LIVE_BENCH" 2>/dev/null || true
  as_daemon chmod g+s "$LIVE_BENCH" 2>/dev/null || true
  # shellcheck disable=SC2086
  as_daemon chmod -R ug+rwX,o-rwx $shared 2>/dev/null || true
  # shellcheck disable=SC2086
  as_daemon find $shared -type d -exec chmod g+s {} + 2>/dev/null || true

  # Seed FPM's default repository configuration so `vybench.bench doctor` and
  # the TUI Marketplace work on a fresh install before `vybench.fpm` is invoked.
  if [ -n "${SNAP_COMMON:-}" ] && ! daemon_test -f "$SNAP_COMMON/.fpm/config.json"; then
    mkdir -p "$SNAP_COMMON/.fpm" 2>/dev/null || as_daemon mkdir -p "$SNAP_COMMON/.fpm" 2>/dev/null || true
    if [ "$(id -u)" = "0" ]; then
      chown -h "$DAEMON_USER:$DAEMON_USER" "$SNAP_COMMON/.fpm" 2>/dev/null || true
    fi
    as_daemon chmod 0775 "$SNAP_COMMON/.fpm" 2>/dev/null || true
    # shellcheck disable=SC2016
    as_daemon bash -c 'cat > "$1" && chmod 0664 "$1"' bash "$SNAP_COMMON/.fpm/config.json" <<'FPMEOF' 2>/dev/null || true
{
  "repositories": {
    "vyogo": {
      "name": "vyogo",
      "url": "https://fpm.vyogo.tech",
      "priority": 0
    }
  }
}
FPMEOF
  fi

  # Point this bench at the configured MariaDB/Redis (bundled or external).
  sync_datastore_config "$LIVE_BENCH"
}

# Repair a materialised bench's env/, sites/, Procfile and apps/frappe git status.
# Safe and idempotent: run both during materialisation and on upgrade/configure so
# existing developer benches pick up new snap fixes automatically.
repair_materialised_env() {
  local B="${1:-$LIVE_BENCH}"
  local SRC="$SNAP/opt/frappe-bench"
  local rel target sp_list sp APP PTH pth_import FRAPPE_CMDS REVERT_PY rc

  # Clean up stale self-loop symlinks created by pre-hotfix revisions where
  # `bootstrap_common` checked `[ ! -e ... ]` as root without CAP_DAC_OVERRIDE
  # and created apps/apps, env/env, sites/assets/assets.
  for rel in apps/apps env/env sites/assets/assets; do
    if daemon_test -L "$B/$rel"; then
      target="$(as_daemon readlink "$B/$rel" 2>/dev/null || true)"
      case "$target" in
        "/snap/${SNAP_NAME}/"*|"${SNAP_STABLE}/"*|"/snap/vybench/"*)
          as_daemon rm -f "$B/$rel" 2>/dev/null || true
          ;;
      esac
    fi
  done

  # The venv's interpreter link is relative (../../../../usr/bin/python3.14),
  # which counts four levels from $SNAP/opt/frappe-bench/env/bin but dangles
  # from $SNAP_COMMON. Repoint it at the revision-stable interpreter, update
  # pyvenv.cfg, and rewrite Python text script shebangs (never touching ELF
  # binaries such as uv/uvx).
  if daemon_test -d "$B/env/bin"; then
    if daemon_test -L "$B/env/bin/python3.14" || daemon_test -f "$B/env/bin/python3.14" || daemon_test -d "$B/env/lib/python3.14"; then
      as_daemon ln -sfn "$SNAP_STABLE/usr/bin/python3.14" "$B/env/bin/python3.14"
      as_daemon ln -sfn python3.14 "$B/env/bin/python3"
      as_daemon ln -sfn python3.14 "$B/env/bin/python"
      if daemon_test -f "$B/env/pyvenv.cfg"; then
        as_daemon sed -i \
          -e "s|^home = .*|home = $SNAP_STABLE/usr/bin|" \
          -e "s|^executable = .*|executable = $SNAP_STABLE/usr/bin/python3.14|" \
          -e "s|^base-executable = .*|base-executable = $SNAP_STABLE/usr/bin/python3.14|" \
          "$B/env/pyvenv.cfg" 2>/dev/null || true
      fi
      daemon_test -e "$B/env/bin/python3.14" || echo "WARNING: materialised venv python is dangling" >&2
    fi
    if ! as_daemon "$SNAP/opt/frappe-bench/env/bin/python3.14" -I - "$B/env/bin" <<'PYEOF'
import os, re, sys, tempfile

bin_dir = sys.argv[1]
target_line = f"#!{bin_dir}/python3\n".encode("utf-8")
py_shebang = re.compile(rb"^#!.*python[^\r\n]*(?:\r?\n|$)")

for name in os.listdir(bin_dir):
    path = os.path.join(bin_dir, name)
    if os.path.islink(path) or not os.path.isfile(path):
        continue
    with open(path, "rb") as fh:
        head = fh.read(2)
        if head != b"#!":
            continue
        rest = fh.read()
    data = head + rest
    nl = data.find(b"\n")
    first = data if nl < 0 else data[: nl + 1]
    if not py_shebang.match(first):
        continue
    if first == target_line:
        continue
    new_data = target_line + (b"" if nl < 0 else data[nl + 1 :])
    st = os.stat(path)
    fd, tmp = tempfile.mkstemp(prefix=".vybench-", dir=bin_dir)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(new_data)
        os.chmod(tmp, st.st_mode & 0o7777)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
PYEOF
    then
      echo "WARNING: could not rewrite python script shebangs in $B/env/bin" >&2
    fi
  fi

  # Rewrite build-time and squashfs paths in site-packages metadata (.pth,
  # .egg-link, __editable__*.py, direct_url.json) to point to $B.
  # Discover site-packages through as_daemon so root without CAP_DAC_OVERRIDE
  # does not fail globbing a 0770 snap_daemon tree.
  # shellcheck disable=SC2016
  sp_list="$(as_daemon bash -c 'for d in "$1"/env/lib/python*/site-packages; do [ -d "$d" ] && printf "%s\n" "$d"; done' bash "$B" 2>/dev/null || true)"
  while IFS= read -r sp; do
    [ -n "$sp" ] || continue
    # Metadata files only ever live at top-level (*.pth, *.egg-link,
    # __editable__*.py) or inside *.dist-info/ (direct_url.json). Bounding to
    # -maxdepth 2 avoids walking ~38k library files on every configure hook.
    as_daemon find "$sp" -maxdepth 2 -type f \( -name "*.pth" -o -name "*.egg-link" -o -name "__editable__*.py" -o -name "direct_url.json" \) \
      -exec sed -i \
        -e "s|/tmp/vybench/parts/frappe-bench/install/opt/frappe-bench|$B|g" \
        -e "s|/root/parts/frappe-bench/install/opt/frappe-bench|$B|g" \
        -e "s|$SNAP/opt/frappe-bench|$B|g" \
        -e "s|/snap/vybench/current/opt/frappe-bench|$B|g" \
        -e "s|/snap/${SNAP_NAME}/current/opt/frappe-bench|$B|g" \
        {} + 2>/dev/null || true
    # Belt-and-suspenders: forcibly rewrite the known editable-install .pth files
    for APP in frappe erpnext hrms; do
      PTH="$sp/${APP}.pth"
      daemon_test -f "$PTH" && as_daemon sed -i "s|/snap/${SNAP_NAME}/current/opt/frappe-bench/apps/${APP}|$B/apps/${APP}|g" "$PTH" 2>/dev/null || true
    done
    # Register the snap runtime compatibility shim on the materialised venv's
    # sys.path so interpreters started with PYTHONPATH cleared still load the
    # psutil nice/ionice confinement shim without touching apps/frappe. Line 1
    # adds the directory; line 2 imports the shim directly, which does not
    # depend on our sitecustomize.py winning the module search, and is a no-op
    # when the shim is absent -- this file survives `snap revert` to a revision
    # without it, where a bare `import` would print a traceback on every
    # interpreter start. Keep in sync with snapcraft.yaml. Written to a temp
    # file and renamed so a half-written .pth can never be left behind.
    pth_import='import importlib.util as _u; _u.find_spec("_vybench_snap_shim") and __import__("_vybench_snap_shim")'
    # shellcheck disable=SC2016
    if ! as_daemon bash -c 'printf "%s\n%s\n" "$1" "$2" > "$3.tmp" && chmod 0660 "$3.tmp" && mv -f "$3.tmp" "$3"' \
         bash "$SNAP_STABLE/lib/python" "$pth_import" "$sp/_vybench_snap.pth"; then
      echo "WARNING: could not write $sp/_vybench_snap.pth; the psutil confinement shim" \
           "will only load when PYTHONPATH includes $SNAP_STABLE/lib/python" >&2
    fi
  done <<< "$sp_list"

  # Seed Procfile from the packaged bench if missing so `bench start` works in
  # developer mode without stomping on any developer-edited Procfile.
  if ! daemon_test -f "$B/Procfile" && [ -f "$SRC/Procfile" ]; then
    as_daemon cp "$SRC/Procfile" "$B/Procfile" 2>/dev/null || true
    as_daemon chmod 0660 "$B/Procfile" 2>/dev/null || true
  fi

  # Older snap revisions patched apps/frappe/frappe/commands/__init__.py in
  # place to wrap set_low_prio() in try/except, leaving `git -C apps/frappe
  # status` dirty. The confinement fix now lives in $SNAP/lib/python outside
  # all app repos; if a prior revision left that exact patch behind on this
  # bench, restore the original lines so upgrades recover a clean git tree.
  # The helper only ever reverts vybench's own patch (see its docstring) and
  # reports, rather than hides, anything it cannot handle.
  FRAPPE_CMDS="$B/apps/frappe/frappe/commands/__init__.py"
  REVERT_PY="$SNAP/lib/vybench/revert_frappe_low_prio_patch.py"
  if daemon_test -f "$FRAPPE_CMDS"; then
    if [ ! -f "$REVERT_PY" ]; then
      echo "WARNING: $REVERT_PY missing from this snap; cannot check $FRAPPE_CMDS for the legacy patch" >&2
    else
      # `|| rc=$?` rather than a bare call + $?: callers may run under set -e.
      rc=0
      as_daemon "$SNAP/opt/frappe-bench/env/bin/python3.14" -I "$REVERT_PY" "$FRAPPE_CMDS" || rc=$?
      case "$rc" in
        0) ;;
        2) ;;  # helper already printed a warning; the file was left as-is
        *) echo "WARNING: could not check/restore $FRAPPE_CMDS (exit $rc);" \
                "run 'git -C $B/apps/frappe status' to inspect" >&2 ;;
      esac
    fi
  fi
}

# Copy apps/ and env/ out of the read-only squashfs into $SNAP_COMMON, turning
# the install into an ordinary, fully writable bench (~1GB).
#
# This is what makes a developer install real: `bench update` and
# `bench switch-to-branch` git-pull into apps/ and pip-install into env/, and
# `bench get-app` / `new-app` / `build` all need to write there too. None of that
# is possible while those trees live in squashfs.
#
# Production deliberately does NOT do this: symlinks into the squashfs keep the
# install immutable and let `snap refresh` / `snap revert` be the upgrade path.
# True when $2 is missing, still a symlink into squashfs, or left half-copied by
# an interrupted non-atomic `cp -a` from an older snap revision (GNU cp holds
# the top-level destination directory at 0700/2700 until the whole tree finishes).
_vb_tree_needs_materialise() {
  local src="$1" dst="$2" mode=""
  ! daemon_test -d "$dst" && return 0
  daemon_test -L "$dst" && return 0
  if [ -f "$src/pyvenv.cfg" ] && ! daemon_test -f "$dst/pyvenv.cfg"; then
    return 0
  fi
  mode="$(as_daemon stat -c '%a' "$dst" 2>/dev/null || true)"
  case "$mode" in
    ?0?|??0?) return 0 ;;
  esac
  return 1
}

# Materialise $1 -> $2 atomically in a single pass as snap_daemon via
# $SNAP/lib/vybench/materialise_tree.py:
# - sets 0770/0660 (ug+rwX,o-rwx) at mkdir/open time under umask 007 so no
#   post-copy chown/chmod/find walks run over ~226k files;
# - for kind=apps, keeps every node_modules/, its dot-entries (.bin, .vite-temp,
#   .island, .yarn-integrity) and @scope/ dirs real & writable while symlinking
#   top-level package directories to the revision-stable squashfs path (avoiding
#   ~173k small-file copies / ~2 GB that push SATA/LUKS/btrfs past snapd's 5m0s
#   configure hook timeout);
# - stages into `.<name>.vybench-tmp.<pid>` and swaps via rename(2), cleaning up
#   immediately on SIGTERM/SIGINT/SIGHUP so child processes never outlive hooks.
_vb_atomic_materialise_tree() {
  local src="$1" dst="$2" kind="${3:-real}" stable_src="${4:-$1}"
  local py="$SNAP/opt/frappe-bench/env/bin/python3.14"
  local helper="$SNAP/lib/vybench/materialise_tree.py"
  [ -x "$py" ] || py="$(command -v python3 2>/dev/null || true)"
  if [ -n "$py" ] && [ -x "$py" ] && [ -f "$helper" ]; then
    as_daemon "$py" -I "$helper" "$kind" "$src" "$stable_src" "$dst"
    return
  fi

  local stage
  stage="$(dirname "$dst")/.$(basename "$dst").vybench-tmp.$$"
  as_daemon rm -rf "$stage"
  as_daemon cp -RP "$src" "$stage"
  as_daemon chmod -R ug+rwX,o-rwx "$stage"
  as_daemon rm -rf "$dst"
  as_daemon mv "$stage" "$dst"
}

materialise_bench() {
  local B="${1:-$LIVE_BENCH}"
  local SRC="$SNAP/opt/frappe-bench"
  local STABLE_SRC="$SRC"
  local tree kind

  if [ -n "${SNAP:-}" ] && [ -e "$SNAP_STABLE/opt/frappe-bench" ] && [ "$SNAP" -ef "$SNAP_STABLE" ]; then
    STABLE_SRC="$SNAP_STABLE/opt/frappe-bench"
  fi

  if [ ! -d "$B" ]; then
    mkdir -p "$B" 2>/dev/null || true
  fi
  if [ "$(id -u)" = "0" ]; then
    chown -h "$DAEMON_USER:$DAEMON_USER" "$B" 2>/dev/null || true
  fi
  as_daemon chmod u+rwx,g+rwx,o-rwx "$B" 2>/dev/null || true
  as_daemon chmod g+s "$B" 2>/dev/null || true
  as_daemon mkdir -p "$B/sites" 2>/dev/null || true
  as_daemon chmod u+rwx,g+rwx,o-rwx "$B/sites" 2>/dev/null || true
  as_daemon chmod g+s "$B/sites" 2>/dev/null || true

  for tree in apps env; do
    if [ -e "$SRC/$tree" ] && _vb_tree_needs_materialise "$SRC/$tree" "$B/$tree"; then
      echo "materialising $tree/ (this takes a moment)..."
      _vb_atomic_materialise_tree "$SRC/$tree" "$B/$tree" "$tree" "$STABLE_SRC/$tree"
    fi
  done

  # sites/assets holds RELATIVE symlinks (../../apps/<app>/<app>/public), so once
  # copied they resolve against the materialised apps/ automatically.
  if [ -e "$SRC/sites/assets" ] && _vb_tree_needs_materialise "$SRC/sites/assets" "$B/sites/assets"; then
    _vb_atomic_materialise_tree "$SRC/sites/assets" "$B/sites/assets" real "$STABLE_SRC/sites/assets"
  fi

  repair_materialised_env "$B"
}

# Guard for app-tier daemon wrappers (web, worker, scheduler, socketio, nginx).
# The configure hook disables these when a required datastore has provider=none;
# this also covers a manual `snap start`, exiting with a clear explanation
# instead of launching gunicorn/worker/node into a crash loop.
require_datastores_for_service() {
  local svc="${1:-service}" missing=""
  case "$(_vb_active_db_type)" in
    postgres|sqlite) ;;
    *) [ "$VYBENCH_MARIADB" != "none" ] || missing="MariaDB" ;;
  esac
  [ "$VYBENCH_REDIS" != "none" ] || missing="${missing:+$missing and }Redis"
  if [ -n "$missing" ]; then
    echo "$SNAP_NAME.$svc: not starting: $missing is disabled (provider=none)." >&2
    echo "Configure it first: sudo snap set $SNAP_NAME mariadb.provider=bundled|external redis.provider=bundled|external" >&2
    exit 1
  fi
}

# The bench tree is owned by snap_daemon and shared through the snap_daemon
# group in both production and developer modes. Test for actual writability
# rather than group membership -- that is the thing that matters, and it keeps
# quiet whenever access already works.
require_bench_access() {
  [ "$(id -u)" = "0" ] && return 0

  local probe="$LIVE_BENCH/sites"
  [ -d "$probe" ] || return 0            # nothing bootstrapped yet; nothing to check
  [ -w "$probe" ] && return 0            # already writable -- say nothing

  local me
  me="$(id -un 2>/dev/null || echo "$USER")"

  # `id -nG <user>` reads the group database; plain `id -nG` reports this
  # process's credentials, which are fixed when the login session starts. A
  # user in the former but not the latter ran usermod and has not re-logged in
  # -- by far the most common "I did the setup and it still fails" report.
  case " $(id -nG "$me" 2>/dev/null) " in
    *" $DAEMON_USER "*)
      case " $(id -nG 2>/dev/null) " in
        *" $DAEMON_USER "*) ;;
        *)
          cat >&2 <<EOF
$SNAP_NAME: $me is in the '$DAEMON_USER' group, but this login session started
before that was set up, so it does not have the access yet.

  newgrp $DAEMON_USER          # fixes this terminal, or log out and back in
EOF
          return 1
          ;;
      esac
      ;;
  esac

  cat >&2 <<EOF
$SNAP_NAME: the bench at $LIVE_BENCH is owned by '$DAEMON_USER' and is not
writable by $me.

The bench tree is shared through the '$DAEMON_USER' group (in both production
and developer modes). One-time fix, like docker's post-install step:

  sudo usermod -aG $DAEMON_USER $me && newgrp $DAEMON_USER

or run just this command as the service account (no setup needed):

  sudo $SNAP_NAME.bench $*

The installer does the group, the 'bench' alias and (with --dev) developer
mode in one go:
  curl -fsSL https://raw.githubusercontent.com/vyogotech/vybench/main/scripts/install-snap.sh | sh
EOF
  return 1
}

# bench subcommands that write into apps/ or env/. Against a bench that still
# links the read-only squashfs (production, or a `bench new` bench on the
# packaged release) they fail partway through with an EROFS traceback that
# names neither the cause nor the fix -- sometimes after already changing
# sites/apps.txt. Stop them up front instead.
#
# The check is on the layout, not on `snap get mode`: a bench materialised in
# developer mode keeps its writable apps/ and env/ after switching back to
# production, and a bench built by `bench init` never linked the squashfs.
# VYBENCH_SKIP_WRITABLE_CHECK=1 bypasses it.
require_writable_bench() {
  [ -n "${VYBENCH_SKIP_WRITABLE_CHECK:-}" ] && return 0

  # The subcommand is the first non-option argument; --site takes a value.
  local cmd="" sub="" a skip=0
  for a in "$@"; do
    if [ "$skip" = 1 ]; then skip=0; continue; fi
    case "$a" in
      --site) skip=1 ;;
      -*) ;;
      *)
        if [ -z "$cmd" ]; then cmd="$a"; else sub="$a"; break; fi
        ;;
    esac
  done

  case "$cmd" in
    get-app|new-app|remove-app|update|build|watch|pip|switch-to-branch) ;;
    setup) [ "$sub" = "requirements" ] || return 0 ;;
    *) return 0 ;;
  esac

  # Writable when env/ is a real directory in the bench (BENCH_ROOT resolved
  # to it above) and apps/ is not a symlink into the snap.
  if [ "$BENCH_ROOT" = "$LIVE_BENCH" ] && ! daemon_test -L "$LIVE_BENCH/apps"; then
    return 0
  fi

  local shown="$cmd"
  [ "$cmd" = "setup" ] && shown="setup requirements"
  cat >&2 <<EOF
$SNAP_NAME: 'bench $shown' needs a writable apps/ and env/, but the bench at
$LIVE_BENCH still uses the read-only copy inside the snap.

To develop apps (get-app, new-app, build, watch, pip), switch to developer
mode once. It copies apps/ and env/ into the bench (~1 GB, a minute or two)
and keeps your sites:

  sudo snap set $SNAP_NAME mode=developer
EOF
  if [ "$cmd" = "update" ]; then
    cat >&2 <<EOF

To upgrade the packaged Frappe/ERPNext instead, refresh the snap:

  sudo snap refresh $SNAP_NAME
EOF
  fi
  return 1
}

# Exec "$@" as snap_daemon. When already unprivileged (the bench CLI invoked by a
# host user) exec directly -- there is nothing to drop.
#
# --clear-groups, not --init-groups. Under strict confinement snapd's seccomp
# profile for a `system-usernames` snap permits setgroups(0, NULL) and nothing
# else, so initgroups() -- which passes the account's real supplementary list --
# is killed by the filter. Clearing is equivalent here anyway: the only group
# that grants anything is the primary gid, which --regid already sets.
# Point HOME and XDG_* at a writable tree owned by snap_daemon.
# sudo/GHA often leave XDG_CONFIG_HOME=/home/<invoker>/.config; yarn/uv/pip/
# ipython then try to write there and die with EACCES after privilege drop.
export_daemon_runtime_dirs() {
  export HOME="${SNAP_COMMON:-}/bench"
  export XDG_CONFIG_HOME="$HOME/.config"
  export XDG_CACHE_HOME="$HOME/.cache"
  export XDG_DATA_HOME="$HOME/.local/share"
  export YARN_CACHE_FOLDER="$HOME/.cache/yarn"
  export npm_config_cache="$HOME/.cache/npm"
  export UV_CACHE_DIR="$HOME/.cache/uv"
  export PIP_CACHE_DIR="$HOME/.cache/pip"
  export IPYTHONDIR="$HOME/.config/ipython"
  if [ "$(id -u)" = "0" ]; then
    local _vb_d
    for _vb_d in "$HOME/.config" "$HOME/.cache" "$HOME/.local"; do
      [ -e "$_vb_d" ] && chown -hR "$DAEMON_USER:$DAEMON_USER" "$_vb_d" 2>/dev/null || true
    done
  fi
  as_daemon mkdir -p "$XDG_CONFIG_HOME" "$XDG_CACHE_HOME" "$XDG_DATA_HOME" \
            "$YARN_CACHE_FOLDER" "$npm_config_cache" \
            "$UV_CACHE_DIR" "$PIP_CACHE_DIR" "$IPYTHONDIR" 2>/dev/null || true
}

_vb_in_snap_rw() {
  local val="${1:-}" prefix
  [ -n "$val" ] || return 1
  for prefix in "${SNAP_USER_COMMON:-}" "${SNAP_USER_DATA:-}" "${SNAP_COMMON:-}" "/tmp"; do
    [ -n "$prefix" ] || continue
    case "$val" in
      "$prefix"|"$prefix"/*) return 0 ;;
    esac
  done
  return 1
}

# For non-root snap users (snap_daemon group members): AppArmor's `home` plug
# blocks dot-directories directly under /home/<user>/ (.config, .cache, etc.),
# so redirect any unset or host-home XDG/tool dirs into $SNAP_USER_COMMON.
export_user_runtime_dirs() {
  [ -n "${SNAP_USER_COMMON:-}" ] || return 0
  _vb_in_snap_rw "${XDG_CONFIG_HOME:-}"   || export XDG_CONFIG_HOME="$SNAP_USER_COMMON/.config"
  _vb_in_snap_rw "${XDG_CACHE_HOME:-}"    || export XDG_CACHE_HOME="$SNAP_USER_COMMON/.cache"
  _vb_in_snap_rw "${XDG_DATA_HOME:-}"     || export XDG_DATA_HOME="$SNAP_USER_COMMON/.local/share"
  _vb_in_snap_rw "${YARN_CACHE_FOLDER:-}" || export YARN_CACHE_FOLDER="$SNAP_USER_COMMON/.cache/yarn"
  _vb_in_snap_rw "${npm_config_cache:-}"  || export npm_config_cache="$SNAP_USER_COMMON/.cache/npm"
  _vb_in_snap_rw "${UV_CACHE_DIR:-}"      || export UV_CACHE_DIR="$SNAP_USER_COMMON/.cache/uv"
  _vb_in_snap_rw "${PIP_CACHE_DIR:-}"     || export PIP_CACHE_DIR="$SNAP_USER_COMMON/.cache/pip"
  _vb_in_snap_rw "${IPYTHONDIR:-}"        || export IPYTHONDIR="$SNAP_USER_COMMON/.config/ipython"
  mkdir -p "$XDG_CONFIG_HOME" "$XDG_CACHE_HOME" "$XDG_DATA_HOME" \
           "$YARN_CACHE_FOLDER" "$npm_config_cache" \
           "$UV_CACHE_DIR" "$PIP_CACHE_DIR" "$IPYTHONDIR" 2>/dev/null || true
}

run_as_daemon() {
  if [ "$(id -u)" = "0" ]; then
    export_daemon_runtime_dirs
    exec setpriv --reuid="$DAEMON_USER" --regid="$DAEMON_USER" --clear-groups "$@"
  fi
  export_user_runtime_dirs
  exec "$@"
}

# Like run_as_daemon, but enters $1 as the working directory before exec'ing
# the rest. The cd MUST happen after setpriv: bootstrap_common's share_mode
# leaves the bench at 0770 owned by snap_daemon, and root inside a strict snap
# has no CAP_DAC_OVERRIDE, so `cd "$LIVE_BENCH"` as root fails with
# "Permission denied". Measured on the appliance: the first service to start
# after a bench switch wins (cd while still 0775, then strips other bits);
# worker / socketio / watch then die in a restart loop. web-wrapper already
# avoided this by passing gunicorn --chdir after setpriv; this helper is the
# same idea for every other service and for `sudo vybench.bench`.
run_as_daemon_in() {
  local dir="$1"; shift
  if [ "$(id -u)" = "0" ]; then
    export_daemon_runtime_dirs
    # shellcheck disable=SC2016
    exec setpriv --reuid="$DAEMON_USER" --regid="$DAEMON_USER" --clear-groups \
      bash -c 'cd "$1" || exit 1; shift; exec "$@"' bash "$dir" "$@"
  fi
  export_user_runtime_dirs
  cd "$dir" || exit 1
  exec "$@"
}

# Re-exec the calling script itself as snap_daemon, so that every command after
# this point runs unprivileged. Use this instead of run_as_daemon when a wrapper
# has to run several commands unprivileged (e.g. mariadb-install-db then
# mariadbd). Call it AFTER bootstrap_common, which needs root to chown.
# Returns normally when already unprivileged, so the script simply continues.
reexec_as_daemon() {
  if [ "$(id -u)" = "0" ]; then
    export_daemon_runtime_dirs
    exec setpriv --reuid="$DAEMON_USER" --regid="$DAEMON_USER" --clear-groups "$@"
  fi
  export_user_runtime_dirs
}

# Current install mode: "production" (default) or "developer".
# Set with: snap set vybench mode=developer
get_mode() {
  local m
  m=$(snapctl get mode 2>/dev/null) || m=""
  case "$m" in
    developer|dev) echo developer ;;
    *)             echo production ;;
  esac
}

# Read a value out of common_site_config.json (empty string if absent).
site_conf() {
  local bench="${LIVE_BENCH:-${SNAP_COMMON:-}/bench}"
  local path="$bench/sites/common_site_config.json"
  daemon_test -f "$path" || { echo ""; return; }
  as_daemon "$BENCH_PY" - "$path" "$1" <<'PYEOF' 2>/dev/null || true
import json, sys
path, key = sys.argv[1], sys.argv[2]
try:
    with open(path) as fh:
        print(json.load(fh).get(key, "") or "")
except Exception:
    print("")
PYEOF
}
