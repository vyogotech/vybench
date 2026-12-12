#!/usr/bin/env python3
"""Atomically materialise a snap squashfs bench tree into $SNAP_COMMON.

snapd enforces a hard 5m0s timeout on every hook, including `configure` when
`snap set vybench mode=developer` runs `materialise_bench`. A naive `cp -a`
plus recursive `chown -hR`, `chmod -R`, and `find -exec chmod g+s` over the
packaged bench touches ~226,000 files (~3.86 GB, ~173,000 of which live inside
`apps/**/node_modules`), exceeding 5m0s on SATA/LUKS/btrfs disks and leaving a
half-copied mode-0700 directory behind if killed mid-way.

This helper solves both the timeout and the partial-copy hazard:

1. Permissions at creation time: runs under umask 007 (as `snap_daemon`), creating
   directories as 0770 (inheriting setgid from the bench root automatically) and
   files as 0770/0660 (`ug+rwX,o-rwx`) in `open(2)`, eliminating three 226k-file
   post-copy permission walks.
2. Package-level `node_modules` link farm (`kind == "apps"`): every
   `node_modules` directory itself, its dot-entries (`.bin`, `.vite-temp`,
   `.island`, `.yarn-integrity`, etc.), and `@scope` namespaces are created as
   real writable directories/files, while each top-level package directory
   (`<pkg>` and `@scope/<pkg>`) symlinks to the revision-stable squashfs path.
   That keeps `.gitignore` (`node_modules/`), Vite/Island caches, and `yarn`
   (`install`, `add`, `upgrade`, `remove` unlink the package symlink cleanly)
   working while avoiding ~173,000 small-file copies (~2 GB).
3. Atomic staging & signal cleanup: stages into `.<name>.vybench-tmp.<pid>` in
   the destination parent directory and renames into place only after the copy
   is complete. `SIGTERM`/`SIGINT`/`SIGHUP` remove the staging directory and
   exit immediately so child processes never outlive a timed-out hook.

Usage:
  materialise_tree.py <apps|real> <src_dir> <stable_src_dir> <dst_dir>
"""

import os
import shutil
import signal
import stat
import sys

_USE_CFR = hasattr(os, "copy_file_range")


def _remove_any(path):
    try:
        if os.path.islink(path) or not os.path.isdir(path):
            os.unlink(path)
        else:
            shutil.rmtree(path, ignore_errors=True)
    except FileNotFoundError:
        pass


def clean_stale_staging(parent, name):
    """Delete leftover staging/old directories from a prior SIGKILL or crash."""
    prefixes = (f".{name}.vybench-tmp.", f".{name}.vybench-old.")
    try:
        entries = list(os.scandir(parent))
    except OSError:
        return
    for entry in entries:
        if entry.name.startswith(prefixes):
            _remove_any(entry.path)


def _copy_fds(fd_in, fd_out, size):
    global _USE_CFR
    rem = size
    if _USE_CFR and rem > 0:
        try:
            while rem > 0:
                n = os.copy_file_range(fd_in, fd_out, min(rem, 1 << 23))
                if n == 0:
                    break
                rem -= n
            if rem == 0:
                return
        except OSError:
            _USE_CFR = False
        os.lseek(fd_in, size - rem, os.SEEK_SET)
        os.lseek(fd_out, size - rem, os.SEEK_SET)

    while True:
        chunk = os.read(fd_in, 1 << 20)
        if not chunk:
            break
        view = memoryview(chunk)
        written = 0
        total = len(chunk)
        while written < total:
            written += os.write(fd_out, view[written:])


def copy_file(src_path, dst_path, st_mode, st_size=None):
    mode = 0o770 if (st_mode & 0o111) else 0o660
    fd_in = os.open(src_path, os.O_RDONLY)
    try:
        if st_size is None:
            st_size = os.fstat(fd_in).st_size
        fd_out = os.open(dst_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        try:
            if st_size > 0:
                _copy_fds(fd_in, fd_out, st_size)
        finally:
            os.close(fd_out)
    finally:
        os.close(fd_in)


def copy_real_tree(src_dir, dst_dir):
    os.mkdir(dst_dir, 0o770)
    with os.scandir(src_dir) as it:
        for entry in it:
            sp = entry.path
            dp = os.path.join(dst_dir, entry.name)
            if entry.is_symlink():
                os.symlink(os.readlink(sp), dp)
            elif entry.is_dir(follow_symlinks=False):
                copy_real_tree(sp, dp)
            elif entry.is_file(follow_symlinks=False):
                st = entry.stat(follow_symlinks=False)
                copy_file(sp, dp, st.st_mode, st.st_size)


def _is_writable_sp_meta_file(name):
    return (
        name == "direct_url.json"
        or name.endswith((".pth", ".egg-link"))
        or name.startswith("__editable__")
    )


def copy_env_tree(src_dir, stable_dir, dst_dir, in_site_packages=False, rel_depth=0):
    """Materialise a Python virtualenv with writable structure/metadata and linked libs.

    Every directory (including package directories and ``__pycache__``), console
    script shebang target in ``bin/``, ``pyvenv.cfg``, editable/path hook
    (``*.pth``, ``*.egg-link``, ``__editable__*``), and ``*.dist-info`` /
    ``*.egg-info`` metadata directory is created as a real writable directory or
    file. Read-only library files inside ``site-packages/`` (and large standalone
    ELF tools ``bin/uv`` and ``bin/uvx``) symlink to ``stable_dir`` so ``pip``
    and ``uv pip`` can install, upgrade, and uninstall any package cleanly
    (unlinking file symlinks inside writable directories without touching
    squashfs) while avoiding ~1.45 GB of redundant copies during ``configure``.
    """
    os.mkdir(dst_dir, 0o770)
    is_top_bin = (rel_depth == 1 and os.path.basename(src_dir) == "bin")
    with os.scandir(src_dir) as it:
        for entry in it:
            name = entry.name
            sp = entry.path
            dp = os.path.join(dst_dir, name)
            st_p = os.path.join(stable_dir, name)
            if entry.is_symlink():
                os.symlink(os.readlink(sp), dp)
            elif entry.is_dir(follow_symlinks=False):
                if in_site_packages and name.endswith((".dist-info", ".egg-info")):
                    copy_real_tree(sp, dp)
                else:
                    copy_env_tree(
                        sp,
                        st_p,
                        dp,
                        in_site_packages=(in_site_packages or name == "site-packages"),
                        rel_depth=rel_depth + 1,
                    )
            elif entry.is_file(follow_symlinks=False):
                if (in_site_packages and not _is_writable_sp_meta_file(name)) or (
                    is_top_bin and name in ("uv", "uvx")
                ):
                    os.symlink(st_p, dp)
                else:
                    st = entry.stat(follow_symlinks=False)
                    copy_file(sp, dp, st.st_mode, st.st_size)


def populate_node_modules(src_nm, stable_nm, dst_nm):
    os.mkdir(dst_nm, 0o770)
    with os.scandir(src_nm) as it:
        for entry in it:
            name = entry.name
            sp = entry.path
            dp = os.path.join(dst_nm, name)
            if entry.is_symlink():
                os.symlink(os.readlink(sp), dp)
            elif name.startswith("."):
                # Keep .bin, .vite-temp, .island, .yarn-integrity, etc. writable.
                if entry.is_dir(follow_symlinks=False):
                    copy_real_tree(sp, dp)
                elif entry.is_file(follow_symlinks=False):
                    st = entry.stat(follow_symlinks=False)
                    copy_file(sp, dp, st.st_mode, st.st_size)
            elif name.startswith("@") and entry.is_dir(follow_symlinks=False):
                os.mkdir(dp, 0o770)
                with os.scandir(sp) as sit:
                    for sub in sit:
                        sdp = os.path.join(dp, sub.name)
                        if sub.is_symlink():
                            os.symlink(os.readlink(sub.path), sdp)
                        elif sub.is_dir(follow_symlinks=False):
                            os.symlink(os.path.join(stable_nm, name, sub.name), sdp)
                        elif sub.is_file(follow_symlinks=False):
                            st = sub.stat(follow_symlinks=False)
                            copy_file(sub.path, sdp, st.st_mode, st.st_size)
            elif entry.is_dir(follow_symlinks=False):
                os.symlink(os.path.join(stable_nm, name), dp)
            elif entry.is_file(follow_symlinks=False):
                st = entry.stat(follow_symlinks=False)
                copy_file(sp, dp, st.st_mode, st.st_size)


def copy_apps_tree(src_dir, stable_dir, dst_dir):
    os.mkdir(dst_dir, 0o770)
    with os.scandir(src_dir) as it:
        for entry in it:
            name = entry.name
            sp = entry.path
            dp = os.path.join(dst_dir, name)
            st_p = os.path.join(stable_dir, name)
            if entry.is_symlink():
                os.symlink(os.readlink(sp), dp)
            elif entry.is_dir(follow_symlinks=False):
                if name == "node_modules":
                    populate_node_modules(sp, st_p, dp)
                else:
                    copy_apps_tree(sp, st_p, dp)
            elif entry.is_file(follow_symlinks=False):
                st = entry.stat(follow_symlinks=False)
                copy_file(sp, dp, st.st_mode, st.st_size)


def materialise_tree(kind, src_dir, stable_src_dir, dst_dir):
    if kind not in ("apps", "env", "real"):
        raise ValueError(f"unsupported tree kind: {kind!r}")
    src_dir = os.path.abspath(src_dir)
    dst_dir = os.path.abspath(dst_dir)
    parent = os.path.dirname(dst_dir)
    name = os.path.basename(dst_dir)
    os.makedirs(parent, mode=0o770, exist_ok=True)
    clean_stale_staging(parent, name)

    pid = os.getpid()
    tmp_dst = os.path.join(parent, f".{name}.vybench-tmp.{pid}")
    old_dst = os.path.join(parent, f".{name}.vybench-old.{pid}")
    prev_umask = os.umask(0o007)
    try:
        if kind == "apps":
            copy_apps_tree(src_dir, stable_src_dir, tmp_dst)
        elif kind == "env":
            copy_env_tree(src_dir, stable_src_dir, tmp_dst)
        else:
            copy_real_tree(src_dir, tmp_dst)

        if os.path.islink(dst_dir) or (os.path.lexists(dst_dir) and not os.path.isdir(dst_dir)):
            os.unlink(dst_dir)
            os.rename(tmp_dst, dst_dir)
        elif os.path.exists(dst_dir):
            os.rename(dst_dir, old_dst)
            try:
                os.rename(tmp_dst, dst_dir)
            except BaseException:
                if not os.path.lexists(dst_dir) and os.path.lexists(old_dst):
                    try:
                        os.rename(old_dst, dst_dir)
                    except OSError:
                        pass
                raise
            finally:
                _remove_any(old_dst)
        else:
            os.rename(tmp_dst, dst_dir)
    except BaseException:
        _remove_any(tmp_dst)
        raise
    finally:
        os.umask(prev_umask)


def is_interrupted_dir(path):
    """Return True if ``path`` looks like a mode-0700 directory left by killed `cp -a`."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode):
        return False
    return (st.st_mode & 0o070) == 0


def main(argv):
    if len(argv) != 5:
        print(
            f"usage: {os.path.basename(argv[0])} <apps|env|real> <src> <stable_src> <dst>",
            file=sys.stderr,
        )
        return 1

    def _on_signal(signum, _frame):
        raise SystemExit(128 + signum)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, _on_signal)

    kind, src_dir, stable_src_dir, dst_dir = argv[1:5]
    try:
        materialise_tree(kind, src_dir, stable_src_dir, dst_dir)
    except OSError as exc:
        print(f"vybench: cannot materialise {dst_dir}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
