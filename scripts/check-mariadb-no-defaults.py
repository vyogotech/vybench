#!/usr/bin/env python3
"""Assert every MariaDB invocation in a wrapper script passes --no-defaults FIRST.

MariaDB only honours --no-defaults when it is the very first argument; anywhere
else it is silently ignored and the server/client reads host option files
(/etc/mysql/my.cnf, /etc/mysql/mariadb.conf.d/*.cnf, ~/.my.cnf, Homebrew's
my.cnf). Inside the snap those host files are visible on WSL2 and non-AppArmor
distros and crash the bundled mariadbd (issue #4).

A plain `grep -c -- --no-defaults` cannot guard this: it counts comments, and it
cannot tell "first argument" from "somewhere on the line". This script joins
backslash-continued lines, skips comments, finds every command whose program is
mariadb-install-db / mariadbd / mariadb / mariadb-admin (bare or by path, quoted
or not, optionally after `exec`) and checks its first argument.

Usage:  check-mariadb-no-defaults.py [--min N] WRAPPER [WRAPPER...]

  --min N   also fail if a file has fewer than N MariaDB invocations (default 1),
            so a refactor that renames the binaries cannot make the check pass
            vacuously.

Exit status: 0 all good, 1 a violation was found, 2 usage error.
"""

import re
import sys

BINARIES = ("mariadb-install-db", "mariadb-admin", "mariadbd", "mariadb")

# Optional leading VAR=val env assignments and/or `exec`, then the program word
# -- optionally quoted, optionally with a directory prefix such as
# "$SNAP/usr/bin/" -- then the first argument (if any).
INVOCATION = re.compile(
    r"""^\s*(?:(?:[A-Za-z_][A-Za-z0-9_]*=(?:"[^"]*"|'[^']*'|\S*)\s+)+)?
        (?:exec\s+)?
        (?P<q>["']?)(?:[^\s"']*/)?(?P<prog>%s)(?P=q)
        (?=\s|$)\s*(?P<first>\S*)""" % "|".join(re.escape(b) for b in BINARIES),
    re.VERBOSE,
)


def logical_lines(text):
    """Yield (line_number, logical_line), joining backslash continuations."""
    buf, start = [], None
    for number, raw in enumerate(text.splitlines(), 1):
        if start is None:
            start = number
        if raw.endswith("\\"):
            buf.append(raw[:-1])
            continue
        buf.append(raw)
        yield start, " ".join(buf)
        buf, start = [], None
    if buf:
        yield start, " ".join(buf)


def check(path, minimum):
    with open(path) as fh:
        text = fh.read()
    found, errors = 0, []
    for number, line in logical_lines(text):
        if line.lstrip().startswith("#"):
            continue
        match = INVOCATION.match(line)
        if not match:
            continue
        found += 1
        if match.group("first") != "--no-defaults":
            errors.append(
                f"{path}:{number}: {match.group('prog')} must have --no-defaults as its "
                f"first argument (got {match.group('first') or 'nothing'!r})"
            )
    if found < minimum:
        errors.append(f"{path}: expected at least {minimum} MariaDB invocations, found {found}")
    return found, errors


def main(argv):
    args = argv[1:]
    minimum = 1
    if len(args) >= 2 and args[0] == "--min":
        try:
            minimum = int(args[1])
        except ValueError:
            print("--min needs an integer", file=sys.stderr)
            return 2
        args = args[2:]
    if not args:
        print(__doc__.strip().splitlines()[0], file=sys.stderr)
        print("usage: check-mariadb-no-defaults.py [--min N] WRAPPER [WRAPPER...]", file=sys.stderr)
        return 2
    failed = False
    for path in args:
        try:
            found, errors = check(path, minimum)
        except OSError as exc:
            print(f"{path}: {exc}", file=sys.stderr)
            failed = True
            continue
        for error in errors:
            print(error, file=sys.stderr)
        if errors:
            failed = True
        else:
            print(f"{path}: {found} MariaDB invocations, all start with --no-defaults")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
