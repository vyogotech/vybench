#!/usr/bin/env python3
"""Undo the in-place set_low_prio() patch older vybench snap revisions applied.

Older revisions of snap-common.sh's materialise_bench() wrapped the body of
frappe.commands.popen.<locals>.set_low_prio in ``try: ... except Exception:
pass`` directly inside apps/frappe/frappe/commands/__init__.py. That left
`git -C apps/frappe status` dirty, which breaks `bench update` /
`switch-to-branch` and makes audits flag a modified framework. The confinement
fix now lives outside every app repo (lib/python/_vybench_snap_shim.py), so on
upgrade this script restores the original lines byte-for-byte.

Only the exact text the old patch produced is reverted. Anything else -- a
pristine file, a newer frappe, or a set_low_prio() a developer edited by hand --
is left untouched.

Usage:  revert_frappe_low_prio_patch.py PATH/TO/frappe/commands/__init__.py

Exit status:
  0  nothing to do, or the legacy patch was reverted (a line is printed)
  1  the file could not be read or written
  2  set_low_prio() is still wrapped in try/except, but not in the exact form
     vybench wrote, so it was left alone (a warning is printed on stderr)
"""

import os
import re
import sys
import tempfile

# The old patch turned
#
#     def set_low_prio():
#         <body indented two tabs>
#
# into
#
#     def set_low_prio():
#         try:
#             <body re-indented by one extra tab; blank lines left as-is>
#         except Exception:
#             pass
#
# immediately before the `proc = subprocess.Popen(` line.
LEGACY_PATCH = re.compile(
    r"(def set_low_prio\(\):)\n\t\ttry:"
    r"(\n\t\t\timport psutil[\s\S]*?)"
    r"\n\t\texcept Exception:\n\t\t\tpass(?=\n\s+proc\s*=)"
)

# Any try: as the first statement of set_low_prio() -- used to detect a wrapped
# body that LEGACY_PATCH does not recognise, which is reported, never modified.
WRAPPED_BODY = re.compile(r"def set_low_prio\(\):\n[ \t]+try:")

NOTHING_TO_DO = "clean"
REVERTED = "reverted"
UNRECOGNISED = "unrecognised"


def _unwrap(match):
    lines = match.group(2).split("\n")
    # The old patch only indented lines that were non-blank after strip(), so
    # only those get a tab removed; whitespace-only lines are restored verbatim.
    dedented = "\n".join(
        line[1:] if line.strip() and line.startswith("\t") else line for line in lines
    )
    return match.group(1) + dedented


def revert(content, baseline=None):
    """Return (new_content, status) for the given source text.

    ``baseline`` is the file as committed at git HEAD, when known. It guards
    against ever "reverting" code that upstream frappe itself ships: a file that
    matches HEAD is never touched, and if HEAD already contains the wrapped
    form (frappe adopted it), it is upstream code, not vybench's patch.
    """
    if baseline is not None:
        if content == baseline:
            return content, NOTHING_TO_DO
        if LEGACY_PATCH.search(baseline):
            return content, NOTHING_TO_DO
    new_content, count = LEGACY_PATCH.subn(_unwrap, content)
    if count:
        return new_content, REVERTED
    if WRAPPED_BODY.search(content) and not (baseline and WRAPPED_BODY.search(baseline)):
        return content, UNRECOGNISED
    return content, NOTHING_TO_DO


def git_head_content(path):
    """Return the file's content at git HEAD, or None if that cannot be told.

    Never raises: no git binary, not a repository, an untracked file or any
    other failure all mean "no baseline", and revert() falls back to matching
    the exact legacy text alone.
    """
    import subprocess

    directory = os.path.dirname(os.path.abspath(path))
    # Both calls are read-only, so trusting the repository regardless of owner
    # is harmless and keeps this working when run as a different uid.
    git = ["git", "-c", "safe.directory=*"]
    try:
        top = subprocess.run(
            git + ["-C", directory, "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout.strip()
        if not top:
            return None
        rel = os.path.relpath(os.path.realpath(path), os.path.realpath(top))
        shown = subprocess.run(
            git + ["-C", top, "show", f"HEAD:{rel.replace(os.sep, '/')}"],
            capture_output=True, timeout=30, check=True,
        )
        return shown.stdout.decode("utf-8")
    except Exception:
        return None


def _write_atomically(path, content):
    directory = os.path.dirname(os.path.abspath(path))
    st = os.stat(path)
    fd, tmp = tempfile.mkstemp(prefix=".vybench-", dir=directory)
    try:
        with os.fdopen(fd, "w", newline="") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, st.st_mode & 0o7777)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def main(argv):
    if len(argv) != 2:
        print(f"usage: {os.path.basename(argv[0])} PATH", file=sys.stderr)
        return 1
    path = argv[1]
    try:
        with open(path, newline="") as fh:
            content = fh.read()
    except OSError as exc:
        print(f"vybench: cannot read {path}: {exc}", file=sys.stderr)
        return 1

    new_content, status = revert(content, git_head_content(path))
    if status == REVERTED:
        try:
            _write_atomically(path, new_content)
        except OSError as exc:
            print(f"vybench: cannot restore {path}: {exc}", file=sys.stderr)
            return 1
        print(f"vybench: restored pristine set_low_prio() in {path} "
              "(legacy snap patch removed)")
        return 0
    if status == UNRECOGNISED:
        print(f"vybench: WARNING: set_low_prio() in {path} is wrapped in try/except "
              "in a form vybench did not write; leaving it untouched. "
              "Check `git diff` in apps/frappe.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
