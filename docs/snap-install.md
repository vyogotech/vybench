# Vybench Snap — Installation & User Guide

A self-contained Frappe & ERPNext orchestration stack for any Linux distribution with `snapd`
(Fedora, Ubuntu, Debian, Arch, RHEL). Python 3.14, MariaDB 11.8, Redis 7, Node.js 24, and
Nginx are bundled directly inside the snap, with an interactive Terminal UI (`vybench.tui`),
multi-bench management, and FPM app installation. Each bench and site chooses MariaDB
(bundled) or PostgreSQL 16 (installed separately on the host, reachable on
127.0.0.1:5432) — the same model as Homebrew's optional `postgresql@16` on macOS. There is
no separate PostgreSQL-flavoured snap.

Nothing is taken from the host, ensuring zero library conflicts and zero host OS pollution.

---

## 1. Install

The quickest route installs the snap and does the one-time setup from §2 (the
`bench`/`fpm`/`vybench-tui` aliases and `snap_daemon` group access) in one go:

```bash
curl --proto '=https' --tlsv1.2 -fsSL https://raw.githubusercontent.com/vyogotech/vybench/main/scripts/install-snap.sh | sh

# For app development, also switch to developer mode (§7):
curl --proto '=https' --tlsv1.2 -fsSL https://raw.githubusercontent.com/vyogotech/vybench/main/scripts/install-snap.sh | sh -s -- --dev

# Or download, inspect, and run from a pinned release tag instead of piping to sh:
curl --proto '=https' --tlsv1.2 -fsSL -o install-snap.sh \
  https://raw.githubusercontent.com/vyogotech/vybench/<tag>/scripts/install-snap.sh
less install-snap.sh && sh install-snap.sh --dry-run
```

It is idempotent (safe to re-run) and takes `--channel`, `--snap-file PATH` (a local
build), `--user NAME`, `--no-alias`, `--no-group` and `--dry-run`; see `--help`.
These steps live in a host-side script rather than a snap hook because a strictly
confined hook cannot create aliases or edit `/etc/group`.

Or install the snap on its own:

```bash
sudo snap install vybench
```

On a DigitalOcean Droplet, site data can live on a Block Storage volume. See [Droplet storage](droplet-storage.md).

Local build:

```bash
sudo snap install --dangerous vybench_16.0.0_amd64.snap
# or, with the setup steps: ./scripts/install-snap.sh --snap-file vybench_16.0.0_amd64.snap
```

Vybench is strictly confined, so it needs no `--classic` flag. The `home`
interface auto-connects on install, which is what lets `bench backup` and
`bench restore` reach files in your home directory. If you keep backups on an
external drive, connect the one interface that is not automatic:

```bash
sudo snap connect vybench:removable-media
```

The install starts MariaDB and Redis, generates a random database root password, and brings
up the full application stack. No post-install step is required to get a working server.
A PostgreSQL-engine bench needs a PostgreSQL 16 server installed separately on the same
host (see §5) — nothing extra to install for MariaDB benches.

---

## 2. CLI Aliasing & Group Access

The snap exposes commands under the `vybench` namespace. Alias them for standard convenience:

```bash
sudo snap alias vybench.bench bench
sudo snap alias vybench.fpm fpm
sudo snap alias vybench.tui vybench-tui
```

Check with `snap aliases vybench`; undo with `sudo snap unalias bench`.

### Granting Access (No `sudo` Required)

The background services run as the unprivileged `snap_daemon` account rather than root.
To run `bench` and `vybench` as your normal host user without `sudo`:

```bash
sudo usermod -aG snap_daemon $USER
newgrp snap_daemon          # or log out and back in
```

This mirrors Docker's `usermod -aG docker $USER`. Membership grants read/write access
to benches and database sockets.

Group membership only applies to login sessions started after it was granted. If
`bench` says you are in `snap_daemon` but this session does not have the access yet,
run `newgrp snap_daemon` or log out and back in.

---

## 3. Interactive Terminal UI (`vybench.tui`)

Launch the full-screen terminal console:

```bash
sudo vybench.tui
# Or: sudo vybench.bench   (with no arguments, in a terminal)
```

It needs `sudo` because benches, the registry and the `current-bench` symlink live in
`/var/snap/vybench/common`, which belongs to root. Bench commands it runs still drop to
`snap_daemon`, as `sudo vybench.bench` always does.

The TUI provides 5 views:
1. **[1] Overview**: Status of the snap's services from `snapctl`, with `[s]` start all,
   `[x]` stop all and `[r]` restart all. Stop and restart leave MariaDB and Redis running.
2. **[2] Sites**: The active bench's sites. `[n]` creates one on any bench, `[o]` opens it in a browser,
   `[B]` backs it up, `[R]` restores a backup, and `[d]` drops it after you type its name. A site left
   over from a failed install is detected and replaced when you create it again.
3. **[3] Marketplace**: Packages from fpm.vyogo.tech with category filters, search (`[/]`),
   an inspector, and `[i]` to install with the bundled `fpm`. `[t]` also installs onto a site.
4. **[4] Logs**: Tails the active bench's `logs/*.log`. Service output goes to the journal:
   `sudo snap logs -f vybench`.
5. **[5] Benches**: `[Enter]` switches, `[n]` creates, `[a]` attaches, `[d]` removes from the registry.

Global hotkeys: `[Tab]` cycles tabs, `[1]`-`[5]` jump to tabs, `[b]` opens Benches, `[q]` quits.

---

## 4. Multi-Bench Management

Run these with `sudo`, for the reason above:

```bash
# List all registered benches (* marks the active bench)
sudo vybench.bench bench list

# Display the active bench
sudo vybench.bench bench current

# Switch the active bench, then restart the services so they serve it
sudo vybench.bench bench switch <name>
sudo snap restart vybench

# Create a bench (the packaged Frappe release is linked in seconds)
sudo vybench.bench bench new <name> [--version VER]

# Register an existing bench, or remove one from the registry (files are kept)
sudo vybench.bench bench attach <name> <path>
sudo vybench.bench bench drop <name>
```

### Frappe Versions

Without `--version`, a new bench links the Frappe release inside the snap and is ready at
once. Any other version is built with `bench init`, which clones Frappe and installs its
Python and Node dependencies. That needs network access, takes several minutes, and uses the
bundled Python 3.14, which an older Frappe release may not support.

```bash
# Frappe 15, built with bench init --frappe-branch version-15
sudo vybench.bench bench new erp-v15 --version 15

# The develop branch
sudo vybench.bench bench new erp-dev --version develop
```

`vybench` detects versions from `__init__.py`, the git branch, `common_site_config.json`,
and Python metadata. Each bench has its own `bench_id`, which namespaces its Redis queues so
jobs from different benches never mix.

---

## 5. Datastores (MariaDB, Redis & PostgreSQL)

Both **MariaDB 11.8** and **Redis 7** are bundled and managed as independent components.
Each has a `provider` setting (`bundled`, `external`, or `none`) that you can choose at
install time or change at any time later:

| Provider | Bundled service | App tier (`web`, workers, `scheduler`, `socketio`, `nginx`) |
| :--- | :--- | :--- |
| `bundled` (default) | Enabled and started by the snap | Runs (in production mode) |
| `external` | Stopped and disabled | Runs against the configured external host/URL |
| `none` | Stopped and disabled | Kept off until a provider is added (a PostgreSQL or SQLite bench does not require MariaDB) |

### Skipping or Choosing External Datastores at Install

```bash
# Skip bundled MariaDB and Redis (add or point at external ones later)
curl -fsSL https://raw.githubusercontent.com/vyogotech/vybench/main/scripts/install-snap.sh \
  | sh -s -- --no-mariadb --no-redis

# Use external MariaDB and Redis from the start
curl -fsSL https://raw.githubusercontent.com/vyogotech/vybench/main/scripts/install-snap.sh \
  | sh -s -- --db-host db.internal --db-port 3306 --redis-url redis://cache.internal:6379

# Use MariaDB / Redis already running on this host (127.0.0.1:3306 / :6379)
curl -fsSL https://raw.githubusercontent.com/vyogotech/vybench/main/scripts/install-snap.sh \
  | sh -s -- --mariadb external --redis external
```

On a fresh install, the installer also purges the empty initial datadir of any skipped or
externalised component. Existing installs are never purged automatically.

### Adding, Switching, or Removing Later

```bash
# Switch to an external MariaDB (stops bundled MariaDB, updates bench config, recycles workers)
sudo snap set vybench mariadb.provider=external mariadb.host=db.internal mariadb.port=3306

# Switch to external Redis (one URL for both, or cache-url and queue-url separately)
sudo snap set vybench redis.provider=external redis.url=redis://cache.internal:6379
sudo snap set vybench redis.provider=external \
  redis.cache-url=redis://cache.internal:6379/0 \
  redis.queue-url=redis://queue.internal:6379/1

# Remove (stop and disable) without deleting data — safe to re-enable later
sudo snap set vybench mariadb.provider=none
sudo snap set vybench redis.provider=none

# Delete the bundled datadir once stopped (refuses if site databases remain unless =force)
sudo snap set vybench mariadb.purge=true    # or mariadb.purge=force after backing up
sudo snap set vybench redis.purge=true

# Add the bundled server back later (reuses preserved data, or initialises fresh if purged)
sudo snap set vybench mariadb.provider=bundled
sudo snap set vybench redis.provider=bundled
```

> **Tip (authenticated Redis):** If your external Redis URL includes a password, prefer setting
> `sudo snap set vybench redis.provider=external` and then updating `redis_cache` / `redis_queue`
> via `bench set-config -g` (or editing `sites/common_site_config.json`, mode `0660`) rather than
> passing credentials on the `snap set` command line. Hand edits are preserved across refreshes
> until you change `redis.*` settings again.

### PostgreSQL & SQLite

There is no separate PostgreSQL-flavoured snap. A PostgreSQL bench talks to an external
PostgreSQL server (default `127.0.0.1:5432`, or any host via `--db-host`). If you only
run PostgreSQL or SQLite benches, you can turn off and purge the bundled MariaDB without
stopping the web and worker services (`sudo snap set vybench mariadb.provider=none`).

### Creating Sites

```bash
# A MariaDB site on the bundled server (over its own UNIX socket)
bench new-site maria.localhost --db-type mariadb --admin-password admin

# A MariaDB site when mariadb.provider=external
bench new-site maria.localhost --admin-password admin \
  --db-root-username root --db-root-password <mariadb-root-password>

# A PostgreSQL site (talks to an external PostgreSQL server)
bench new-site pg.localhost --db-type postgres --admin-password admin \
  --db-root-username postgres --db-root-password <postgres-root-password>
```

### Direct Database Client Tools

The bundled clients isolate themselves from host `/etc/mysql` defaults (`--no-defaults`),
and PostgreSQL (`psql`, `pg_dump`, `pg_restore`) and `sqlite3` clients are bundled inside
the snap environment for `bench`:

```bash
# MariaDB client (bundled server, or pass -h <host> -P <port> for external)
vybench.mysql -u root -p -S /var/snap/vybench/common/run/mysql.sock
vybench.mysqldump -u root -p -S /var/snap/vybench/common/run/mysql.sock <db> > dump.sql
vybench.redis-cli
```

---

## 6. Frappe Package Manager (FPM) Integration

`vybench` bundles the Frappe Package Manager CLI and live TUI marketplace. FPM packages ship
pre-compiled assets, eliminating the need for `yarn`, `node_modules`, or heavy `bench build` steps:

```bash
# Search and browse apps
vybench.fpm search hrms

# Install pre-compiled package into active bench
vybench.fpm install frappe/hrms==15.63.3

# Install app onto site
bench --site dev.localhost install-app hrms
```

---

## 7. Choose an Install Mode

```bash
sudo snap set vybench mode=production   # default
sudo snap set vybench mode=developer
```

|                         | production                            | developer                        |
| ----------------------- | ------------------------------------- | -------------------------------- |
| MariaDB (or PostgreSQL), Redis | running                        | running                          |
| web, workers, scheduler, socketio | running as managed services | **off** — you run `bench serve`  |
| `apps/`, `env/`         | read-only, shared from the snap       | real writable copy (~1.15 GB)    |
| Upgrade with            | `snap refresh` (`snap revert` to roll back) | `bench update`, `bench switch-to-branch` |
| Best for                | servers, demos, CI                    | app development                  |

Switching to `developer` copies `apps/` and `env/` out of the read-only snap into the bench so
`get-app`, `new-app`, source edits, `pip install`, `build` and `watch` all work.

---

## 8. Optional Services & Configuration

```bash
sudo snap set vybench nginx=true          # reverse proxy, production only
sudo snap set vybench nginx-port=8080     # default 8080
sudo snap set vybench watch=true          # asset rebuilder, developer only
sudo snap set vybench bind=0.0.0.0        # expose the web port on the LAN
```

---

## 9. Everyday Service Commands

```bash
snap services vybench                     # what is running
sudo snap restart vybench.web             # restart web tier
sudo snap restart vybench                 # restart all services
sudo snap logs vybench.web -f             # follow live web logs
sudo snap get vybench mode                # check current mode
```

### Data Storage & Paths

All runtime and persistent data lives in `/var/snap/vybench/common`:

| Path | Contents |
| :--- | :--- |
| `benches/<name>/` | Bench root for bench `<name>` (`sites/`, `apps/`, `env/`) |
| `current-bench` | Symlink pointing to the currently active bench |
| `bench/` | Default single-bench root (fully backward compatible) |
| `mariadb/` | MariaDB database storage directory |
| `run/mysql.sock` | MariaDB UNIX domain socket |
| `bench/logs/` | Frappe's own logs for the default bench (each bench has its own `logs/`) |
| `benches.json` | Registry of benches, next to `current-bench` |

`snap remove vybench` keeps this directory as a snapshot; use
`snap remove --purge` to delete it. Back up sites with `bench backup` before
removing anything.
