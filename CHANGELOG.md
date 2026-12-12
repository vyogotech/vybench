# Changelog

All notable changes to vybench are documented in this file.

## [Unreleased]

### Added
- **Modular MariaDB & Redis components (Snap):** Skip bundled MariaDB or Redis at install, point vybench at external servers, disable and purge bundled data safely, or re-enable them later via `snap set vybench mariadb.provider=bundled|external|none` and `redis.provider=bundled|external|none`.
- **One-shot Snap installer:** `scripts/install-snap.sh` installs the snap, aliases `bench`/`fpm`/`vybench-tui`, grants `snap_daemon` group access, and supports `--dev`, `--no-mariadb`, `--db-host`, `--no-redis`, and `--redis-url`.
- **Bundled developer & database tools (Snap):** Shipped `pkg-config`, `postgresql-client` (`psql`, `pg_dump`, `pg_restore`), `sqlite3`, `less`, and Python 3.14 headers for compiling C extensions and running PostgreSQL or SQLite benches.
- **Unified PostgreSQL support:** Retired the separate `vypgbench` snap; `vybench` now handles MariaDB, PostgreSQL, and SQLite benches in one package.
- **Actionable CLI guidance:** `bench` detects stale login sessions after `usermod`, stops developer-only commands (`get-app`, `new-app`, `build`, `pip`, `update`) on read-only production benches with the exact fix, and prevents `--db-host` from silently targeting the local MariaDB socket.
- **Droplet storage guide:** Added `docs/droplet-storage.md` for running site data on DigitalOcean Block Storage.

### Changed
- **Faster Snap builds & cold starts:** Switched Snap packaging to LZO compression (`compression: lzo`).
- **Service startup ordering (Snap):** Ordered web, worker, scheduler, and socketio daemons after MariaDB and Redis with restart backoff.

### Fixed
- **Clean `apps/frappe` git status (Snap):** Stopped patching `frappe/commands/__init__.py` on disk; confinement priority handling now runs via a runtime Python shim, and upgrades automatically revert the legacy edit on existing benches ([#3](https://github.com/vyogotech/vybench/issues/3)).
- **MariaDB crash on WSL2 & non-AppArmor hosts (Snap, Homebrew):** Isolated all MariaDB server and client invocations from host `/etc/mysql` and `my.cnf` files with `--no-defaults` ([#4](https://github.com/vyogotech/vybench/issues/4)).
- **Developer mode & upgrades (Snap):** Fixed bench environment repair across snap refreshes, preserved `apps.txt`, `common_site_config.json`, and Python 3.12 benches, redirected user tool caches inside confinement, and allowed `bench init` without `snap_daemon` group membership.
- **PostgreSQL site creation (Snap, Homebrew):** Stopped the MariaDB UNIX socket from leaking into PostgreSQL `bench new-site` calls.
- **Native `.deb` purge:** Cleaned up site data and `__pycache__` properly on `apt purge`.

### Security
- **Loopback-only bundled Redis (Snap):** Bound the bundled Redis server strictly to `127.0.0.1` with protected mode enabled.
- **Verified FPM self-updates (Snap):** Enforced HTTPS TLS 1.2, SHA-256 checksum verification against release assets, and root-only ownership on system `fpm` binaries.
- **Credential & config hardening:** Removed the generated MariaDB root password from process command lines during first-boot setup (Snap and Homebrew) and added strict validation for `bind`, `nginx-port`, and external datastore settings.

## [16.0.1] - 2026-09-22

### Fixed
- **Snap:** Entered bench directories after dropping to `snap_daemon`, fixing worker and socketio failures on mode-`0770` benches after restart.
- **Snap packaging:** Bundled BusyBox `tar` for backups, shipped `file(1)` for restore checks, and split `chmod`/setgid calls for snapd seccomp compatibility.
- **TUI:** Improved backup/restore, `doctor`, marketplace restart messaging, site/domain removal UX, and database password error handling.

## [16.0.0] - 2026-08-21

### Added
- Initial release of vybench for Frappe v16 and ERPNext across Snap, native `.deb`/`.rpm` (Ubuntu 24.04, Debian 12), and macOS Homebrew.
- Bundled Python 3.14, MariaDB 11.8, Redis 7, Node.js 24, Nginx, interactive Terminal UI (`vybench tui`), multi-bench management, and FPM app marketplace integration.

[Unreleased]: https://github.com/vyogotech/vybench/compare/v16.0.1...HEAD
[16.0.1]: https://github.com/vyogotech/vybench/compare/v16.0.0...v16.0.1
[16.0.0]: https://github.com/vyogotech/vybench/releases/tag/v16.0.0
