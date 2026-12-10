#!/usr/bin/env python3
"""Unit tests for the snap's runtime Python shims and packaging guards.

Covers, without a snap build or network:

  * snap/local/lib/python/_vybench_snap_shim.py (+ sitecustomize.py loader):
    psutil priority setters become best-effort under confinement, loaded both
    via PYTHONPATH and via the venv .pth alone.
  * snap/local/lib/vybench/revert_frappe_low_prio_patch.py: the legacy
    in-place frappe patch is reverted byte-for-byte, and nothing else is ever
    touched.
  * scripts/check-mariadb-no-defaults.py: catches every way --no-defaults can
    go missing from the MariaDB wrappers.
  * snapcraft.yaml / snap-common.sh wiring (PYTHONPATH order, .pth contents).

Run directly (python3 -B scripts/tests/test_snap_runtime.py) or via
scripts/test-packaging-fast.sh.
"""

import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SHIM_DIR = os.path.join(ROOT, "snap", "local", "lib", "python")
REVERT_PY = os.path.join(ROOT, "snap", "local", "lib", "vybench", "revert_frappe_low_prio_patch.py")
MATERIALISE_PY = os.path.join(ROOT, "snap", "local", "lib", "vybench", "materialise_tree.py")
CHECKER = os.path.join(ROOT, "scripts", "check-mariadb-no-defaults.py")
SNAP_WRAPPER = os.path.join(ROOT, "snap", "local", "bin", "mariadb-wrapper")
BREW_WRAPPER = os.path.join(ROOT, "brew", "libexec", "vybench-mariadb-wrapper")
SNAPCRAFT = os.path.join(ROOT, "snap", "snapcraft.yaml")
SNAP_COMMON = os.path.join(ROOT, "snap", "local", "bin", "snap-common.sh")
# The import line both snapcraft.yaml and snap-common.sh write into
# _vybench_snap.pth. Tolerant of the shim being absent (snap revert).
PTH_IMPORT = ('import importlib.util as _u; _u.find_spec("_vybench_snap_shim") '
              'and __import__("_vybench_snap_shim")')


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _read(path):
    with open(path) as fh:
        return fh.read()


def _clean_env(**extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(extra)
    return env


def _have_real_psutil():
    return subprocess.run(
        [sys.executable, "-I", "-c", "import psutil"], capture_output=True
    ).returncode == 0


# A psutil stand-in whose setters fail exactly like a confined process does.
FAKE_PSUTIL = textwrap.dedent('''
    LINUX = True
    IOPRIO_CLASS_IDLE = 3
    class Error(Exception): pass
    class AccessDenied(Error): pass
    class Process:
        def nice(self, value=None):
            if value is None:
                return 0
            raise AccessDenied("setpriority blocked by seccomp")
        def ionice(self, ioclass=None, value=None):
            if ioclass is None:
                if value is not None:
                    raise ValueError("'ioclass' argument must be specified")
                return (2, 4)
            if value is not None and ioclass == IOPRIO_CLASS_IDLE:
                raise ValueError("value must be None for IDLE")
            raise AccessDenied("ioprio_set blocked by seccomp")
''')

# Exactly what frappe.commands.popen does, run in a child process.
SHIM_PROBE = textwrap.dedent('''
    import subprocess, sys
    assert "_vybench_snap_shim" in sys.modules, "shim not loaded"
    assert "psutil" not in sys.modules, "psutil imported eagerly at startup"
    import psutil
    p = psutil.Process()
    assert p.nice() == 0
    assert p.nice(19) is None
    assert p.ionice() == (2, 4)
    assert p.ionice(psutil.IOPRIO_CLASS_IDLE) is None
    for bad in ((None, 2), (psutil.IOPRIO_CLASS_IDLE, 7)):
        try:
            p.ionice(*bad)
        except ValueError:
            pass
        else:
            raise AssertionError("ValueError swallowed for %r" % (bad,))

    def set_low_prio():
        import psutil
        if psutil.LINUX:
            psutil.Process().nice(19)
            psutil.Process().ionice(psutil.IOPRIO_CLASS_IDLE)

    rc = subprocess.call([sys.executable, "-c", "pass"], preexec_fn=set_low_prio)
    assert rc == 0, rc
    print("OK")
''')


class ShimTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="vybench-shim-")
        self.fake = os.path.join(self.tmp, "fake")
        os.makedirs(self.fake)
        with open(os.path.join(self.fake, "psutil.py"), "w") as fh:
            fh.write(FAKE_PSUTIL)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, args, env, code):
        proc = subprocess.run(
            [sys.executable, "-B"] + args + ["-c", code],
            env=env, capture_output=True, text=True, cwd=self.tmp,
        )
        return proc

    def test_pythonpath_route(self):
        """sitecustomize.py first on PYTHONPATH loads the shim."""
        env = _clean_env(PYTHONPATH=os.pathsep.join([SHIM_DIR, self.fake]))
        proc = self._run([], env, SHIM_PROBE)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "OK")
        self.assertEqual(proc.stderr, "")

    def test_pth_route_without_pythonpath(self):
        """The two-line .pth alone loads the shim, even in isolated mode (-I)."""
        site_dir = os.path.join(self.tmp, "site-packages")
        os.makedirs(site_dir)
        with open(os.path.join(site_dir, "_vybench_snap.pth"), "w") as fh:
            fh.write(f"{SHIM_DIR}\n{PTH_IMPORT}\n")
        # -S defers site processing so we can run it on our own directory,
        # exactly as site.main() does for a venv's site-packages.
        code = (
            "import site, sys\n"
            f"site.addsitedir({site_dir!r})\n"
            f"sys.path.insert(0, {self.fake!r})\n"
            "assert 'sitecustomize' not in sys.modules\n" + SHIM_PROBE
        )
        proc = self._run(["-I", "-S"], _clean_env(), code)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "OK")

    def test_shim_survives_reload(self):
        env = _clean_env(PYTHONPATH=os.pathsep.join([SHIM_DIR, self.fake]))
        code = (
            "import importlib, psutil\n"
            "importlib.reload(psutil)\n"
            "assert psutil.Process().nice(19) is None\n"
            "assert psutil.Process().ionice(3) is None\n"
            "print('OK')\n"
        )
        proc = self._run([], env, code)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_double_load_is_idempotent(self):
        """PYTHONPATH and .pth both active: one hook, one patch layer."""
        env = _clean_env(PYTHONPATH=os.pathsep.join([SHIM_DIR, self.fake]))
        code = (
            "import sys, importlib\n"
            "import _vybench_snap_shim as s\n"
            "s.install(); s.install()\n"
            "hooks = [f for f in sys.meta_path if type(f).__name__ == '_VybenchPsutilFinder']\n"
            "assert len(hooks) == 1, hooks\n"
            "import psutil\n"
            "assert psutil.Process.nice.__wrapped__.__qualname__ == 'Process.nice'\n"
            "print('OK')\n"
        )
        proc = self._run([], env, code)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_missing_shim_never_breaks_startup(self):
        """A packaging slip (sitecustomize without the shim) must stay silent."""
        lonely = os.path.join(self.tmp, "lonely")
        os.makedirs(lonely)
        shutil.copy(os.path.join(SHIM_DIR, "sitecustomize.py"), lonely)
        proc = self._run([], _clean_env(PYTHONPATH=lonely), "print('alive')")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "alive")
        self.assertEqual(proc.stderr, "")

    def test_pth_silent_after_snap_revert(self):
        """.pth left behind after `snap revert` to a revision without the shim.

        The materialised venv keeps _vybench_snap.pth, but /snap/<name>/current
        then points at a revision with no lib/python. A bare `import` line
        would print a traceback on every interpreter start.
        """
        site_dir = os.path.join(self.tmp, "site-packages")
        os.makedirs(site_dir)
        with open(os.path.join(site_dir, "_vybench_snap.pth"), "w") as fh:
            fh.write(f"{os.path.join(self.tmp, 'gone', 'lib', 'python')}\n{PTH_IMPORT}\n")
        code = (f"import site; site.addsitedir({site_dir!r})\n"
                "import sys; assert '_vybench_snap_shim' not in sys.modules\n"
                "print('alive')\n")
        proc = self._run(["-I", "-S"], _clean_env(), code)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "alive")
        self.assertEqual(proc.stderr, "")

    def test_shadowed_sitecustomize_still_runs(self):
        """A bench's own sitecustomize keeps working with ours first on the path."""
        user = os.path.join(self.tmp, "user-site")
        os.makedirs(user)
        with open(os.path.join(user, "sitecustomize.py"), "w") as fh:
            fh.write("import builtins\nbuiltins._USER_SITECUSTOMIZE_RAN = True\n")
        env = _clean_env(PYTHONPATH=os.pathsep.join([SHIM_DIR, user, self.fake]))
        code = ("import builtins, sys\n"
                "assert getattr(builtins, '_USER_SITECUSTOMIZE_RAN', False), 'user sitecustomize skipped'\n"
                "assert '_vybench_snap_shim' in sys.modules\n"
                "import psutil; assert psutil.Process().nice(19) is None\n"
                "print('OK')\n")
        proc = self._run([], env, code)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")

    def test_broken_user_sitecustomize_reported_as_before(self):
        """Errors in a user's sitecustomize surface as Python always reported them."""
        user = os.path.join(self.tmp, "user-site")
        os.makedirs(user)
        with open(os.path.join(user, "sitecustomize.py"), "w") as fh:
            fh.write("raise RuntimeError('user sitecustomize is broken')\n")
        baseline = self._run([], _clean_env(PYTHONPATH=user), "print('alive')")
        ours = self._run([], _clean_env(PYTHONPATH=os.pathsep.join([SHIM_DIR, user])),
                         "import sys; assert '_vybench_snap_shim' in sys.modules; print('alive')")
        for proc in (baseline, ours):
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "alive")
            self.assertIn("user sitecustomize is broken", proc.stderr)

    @unittest.skipUnless(_have_real_psutil(), "real psutil not installed")
    @unittest.skipIf(os.geteuid() == 0, "root may raise priority; no EPERM to provoke")
    def test_real_psutil_real_eperm(self):
        """Genuine EPERM from the kernel, as under snap confinement."""
        code = textwrap.dedent('''
            import subprocess, sys, psutil
            p = psutil.Process()
            assert p.nice(-10) is None                       # EPERM swallowed
            assert p.ionice(psutil.IOPRIO_CLASS_RT, 0) is None
            def set_low_prio():
                psutil.Process().nice(-10)
                psutil.Process().ionice(psutil.IOPRIO_CLASS_RT, 0)
            assert subprocess.call([sys.executable, "-c", "pass"], preexec_fn=set_low_prio) == 0
            print("OK")
        ''')
        env = _clean_env(PYTHONPATH=SHIM_DIR)
        proc = subprocess.run([sys.executable, "-B", "-c", code], env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    @unittest.skipUnless(_have_real_psutil(), "real psutil not installed")
    @unittest.skipIf(os.geteuid() == 0, "root may raise priority; no EPERM to provoke")
    def test_real_psutil_control_without_shim(self):
        """Control: without the shim the same preexec_fn really does fail."""
        code = textwrap.dedent('''
            import subprocess, sys, psutil
            def set_low_prio():
                psutil.Process().nice(-10)
            try:
                subprocess.call([sys.executable, "-c", "pass"], preexec_fn=set_low_prio)
            except subprocess.SubprocessError:
                print("FAILED-AS-EXPECTED")
        ''')
        proc = subprocess.run([sys.executable, "-B", "-c", code], env=_clean_env(),
                              capture_output=True, text=True)
        self.assertIn("FAILED-AS-EXPECTED", proc.stdout, proc.stderr)


# --- frappe fixtures ---------------------------------------------------------

POPEN_V15 = (
    "def popen(command, *args, **kwargs):\n"
    "\toutput = kwargs.get(\"output\", True)\n"
    "\n"
    "\tdef set_low_prio():\n"
    "\t\timport psutil\n"
    "\n"
    "\t\tif psutil.LINUX:\n"
    "\t\t\tpsutil.Process().nice(19)\n"
    "\t\t\tpsutil.Process().ionice(psutil.IOPRIO_CLASS_IDLE)\n"
    "\t\telif psutil.WINDOWS:\n"
    "\t\t\tpsutil.Process().nice(psutil.IDLE_PRIORITY_CLASS)\n"
    "\t\t\tpsutil.Process().ionice(psutil.IOPRIO_VERYLOW)\n"
    "\t\telse:\n"
    "\t\t\tpsutil.Process().nice(19)\n"
    "\n"
    "\tproc = subprocess.Popen(\n"
    "\t\tcommand,\n"
    "\t\tpreexec_fn=set_low_prio,\n"
    "\t)\n"
)
POPEN_DEVELOP = POPEN_V15.replace(
    "\t\telse:\n\t\t\tpsutil.Process().nice(19)\n",
    "\t\telse:\n\t\t\tpsutil.Process().nice(19)\n\t\t\t# ionice not supported\n",
)
# Upstream adopting a try/except of its own: must never be "reverted".
POPEN_UPSTREAM_TRY = POPEN_V15.replace(
    "\t\timport psutil\n",
    "\t\ttry:\n\t\t\timport psutil\n\t\texcept ImportError:\n\t\t\treturn\n",
)


def legacy_patch(content):
    """Byte-for-byte copy of what old snap-common.sh revisions did in place."""
    if 'def set_low_prio():' in content and 'try:' not in content.split('def set_low_prio():')[1].split('proc = subprocess.Popen')[0]:
        pattern = r'(def set_low_prio\(\):)(\n\s+import psutil[\s\S]*?)(?=\n\s+proc\s*=)'

        def wrap_try(m):
            lines = m.group(2).split('\n')
            indented = '\n'.join('\t' + line if line.strip() else line for line in lines)
            return m.group(1) + '\n\t\ttry:' + indented + '\n\t\texcept Exception:\n\t\t\tpass'

        return re.sub(pattern, wrap_try, content)
    return content


class RevertTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load(REVERT_PY, "revert_frappe_low_prio_patch")

    def test_roundtrip(self):
        for name, pristine in (("v15", POPEN_V15), ("develop", POPEN_DEVELOP)):
            with self.subTest(name):
                patched = legacy_patch(pristine)
                self.assertNotEqual(patched, pristine)
                out, status = self.mod.revert(patched)
                self.assertEqual(status, self.mod.REVERTED)
                self.assertEqual(out, pristine)
                # ...and with a git baseline available.
                out, status = self.mod.revert(patched, pristine)
                self.assertEqual((out, status), (pristine, self.mod.REVERTED))

    def test_pristine_untouched(self):
        for pristine in (POPEN_V15, POPEN_DEVELOP):
            self.assertEqual(self.mod.revert(pristine), (pristine, self.mod.NOTHING_TO_DO))
            self.assertEqual(self.mod.revert(pristine, pristine), (pristine, self.mod.NOTHING_TO_DO))

    def test_git_clean_file_never_touched(self):
        """If HEAD itself carries the wrapped form, it is upstream code."""
        patched = legacy_patch(POPEN_V15)
        self.assertEqual(self.mod.revert(patched, patched), (patched, self.mod.NOTHING_TO_DO))
        other_edit = patched + "\n# local edit\n"
        self.assertEqual(self.mod.revert(other_edit, patched), (other_edit, self.mod.NOTHING_TO_DO))

    def test_unrecognised_wrap_reported_not_modified(self):
        out, status = self.mod.revert(POPEN_UPSTREAM_TRY)
        self.assertEqual((out, status), (POPEN_UPSTREAM_TRY, self.mod.UNRECOGNISED))
        # Upstream form in HEAD: not ours to report.
        self.assertEqual(self.mod.revert(POPEN_UPSTREAM_TRY + "#\n", POPEN_UPSTREAM_TRY)[1],
                         self.mod.NOTHING_TO_DO)

    def test_other_local_edits_preserved(self):
        patched = legacy_patch(POPEN_V15) + "\n# developer's own change\n"
        out, status = self.mod.revert(patched, POPEN_V15)
        self.assertEqual(status, self.mod.REVERTED)
        self.assertEqual(out, POPEN_V15 + "\n# developer's own change\n")


@unittest.skipUnless(shutil.which("git"), "git not installed")
class RevertCliTests(unittest.TestCase):
    """End-to-end through the CLI against a real git checkout."""

    def setUp(self):
        self.repo = tempfile.mkdtemp(prefix="vybench-frappe-")
        self.path = os.path.join(self.repo, "frappe", "commands", "__init__.py")
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as fh:
            fh.write(POPEN_DEVELOP)
        os.chmod(self.path, 0o640)
        git = ["git", "-C", self.repo, "-c", "user.email=t@t", "-c", "user.name=t"]
        subprocess.run(git[:3] + ["init", "-q"], check=True)
        subprocess.run(git + ["add", "-A"], check=True)
        subprocess.run(git + ["commit", "-qm", "frappe"], check=True)

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def _cli(self):
        return subprocess.run([sys.executable, "-I", REVERT_PY, self.path],
                              capture_output=True, text=True, env=_clean_env())

    def _status(self):
        return subprocess.run(["git", "-C", self.repo, "status", "--porcelain"],
                              capture_output=True, text=True, check=True).stdout

    def test_restores_clean_git_tree(self):
        with open(self.path, "w") as fh:
            fh.write(legacy_patch(POPEN_DEVELOP))
        self.assertNotEqual(self._status(), "")
        proc = self._cli()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("restored pristine set_low_prio()", proc.stdout)
        self.assertEqual(self._status(), "")
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o640)
        self.assertEqual([f for f in os.listdir(os.path.dirname(self.path)) if f.startswith(".vybench-")], [])
        # Second run: nothing to do, nothing printed.
        proc = self._cli()
        self.assertEqual((proc.returncode, proc.stdout), (0, ""))

    def test_clean_tree_is_silent_noop(self):
        before = os.stat(self.path)
        proc = self._cli()
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""))
        self.assertEqual(os.stat(self.path).st_ino, before.st_ino)

    def test_unrecognised_exit_2(self):
        with open(self.path, "w") as fh:
            fh.write(POPEN_UPSTREAM_TRY)
        proc = self._cli()
        self.assertEqual(proc.returncode, 2)
        self.assertIn("WARNING", proc.stderr)
        self.assertEqual(_read(self.path), POPEN_UPSTREAM_TRY)

    def test_missing_file_exit_1(self):
        os.unlink(self.path)
        self.assertEqual(self._cli().returncode, 1)


class MariadbCheckerTests(unittest.TestCase):
    def _check(self, text, minimum=5):
        with tempfile.NamedTemporaryFile("w", suffix="-wrapper", delete=False) as fh:
            fh.write(text)
        try:
            return subprocess.run([sys.executable, CHECKER, "--min", str(minimum), fh.name],
                                  capture_output=True, text=True)
        finally:
            os.unlink(fh.name)

    def test_shipped_wrappers_pass(self):
        proc = subprocess.run([sys.executable, CHECKER, "--min", "5", SNAP_WRAPPER, BREW_WRAPPER],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_every_single_removal_is_caught(self):
        for path in (SNAP_WRAPPER, BREW_WRAPPER):
            text = _read(path)
            # Only real flags, not the explanatory comment.
            spots = [m.start() for m in re.finditer(r"--no-defaults", text)
                     if not text[text.rfind("\n", 0, m.start()) + 1:m.start()].lstrip().startswith("#")]
            self.assertGreaterEqual(len(spots), 5)
            for i, pos in enumerate(spots):
                with self.subTest(path=os.path.basename(path), occurrence=i):
                    mutated = text[:pos] + "--verbose" + text[pos + len("--no-defaults"):]
                    self.assertEqual(self._check(mutated).returncode, 1)

    def test_flag_not_first_is_caught(self):
        text = '"$SNAP/usr/sbin/mariadbd" \\\n  --basedir=/x \\\n  --no-defaults\n'
        self.assertEqual(self._check(text, minimum=1).returncode, 1)

    def test_comment_does_not_count(self):
        text = "# --no-defaults must be first\nexec mariadbd --basedir=/x\n"
        self.assertEqual(self._check(text, minimum=1).returncode, 1)

    def test_forms_recognised(self):
        text = textwrap.dedent('''\
            exec "$SNAP/usr/sbin/mariadbd" \\
              --no-defaults \\
              --port=3306
            mariadb --no-defaults -u root -e "
              SELECT 1;"
            /usr/bin/mariadb-admin --no-defaults ping
            'mariadb-install-db' --no-defaults --datadir=/d
            echo "mariadb is starting"
            start_process "mariadb" wrapper
        ''')
        proc = self._check(text, minimum=4)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("4 MariaDB invocations", proc.stdout)

    def test_min_guard(self):
        self.assertEqual(self._check("echo nothing here\n", minimum=1).returncode, 1)


class WiringTests(unittest.TestCase):
    def test_pythonpath_is_only_shim_dir(self):
        yaml_line = re.search(r"^\s*PYTHONPATH:\s*(\S+)", _read(SNAPCRAFT), re.M).group(1)
        self.assertEqual(yaml_line, "$SNAP/lib/python")
        sh_line = re.search(r'^export PYTHONPATH="([^"]+)"', _read(SNAP_COMMON), re.M).group(1)
        self.assertEqual(sh_line, "$SNAP/lib/python")

    def test_path_puts_snap_bin_and_venv_before_usr_bin(self):
        yaml_path = re.search(r"^\s*PATH:\s*(\S+)", _read(SNAPCRAFT), re.M).group(1)
        parts = yaml_path.split(":")
        self.assertLess(parts.index("$SNAP/bin"), parts.index("$SNAP/usr/bin"))
        self.assertLess(parts.index("$SNAP/opt/frappe-bench/env/bin"), parts.index("$SNAP/usr/bin"))

        sh_path = re.search(r'^export PATH="([^"]+)"', _read(SNAP_COMMON), re.M).group(1)
        sh_parts = sh_path.split(":")
        self.assertLess(sh_parts.index("$SNAP/bin"), sh_parts.index("$SNAP/usr/bin"))
        self.assertLess(sh_parts.index("$BENCH_ROOT/env/bin"), sh_parts.index("$SNAP/usr/bin"))

    def test_pth_imports_shim(self):
        # Both writers must emit the exact same, revert-tolerant import line.
        self.assertIn(f"'{PTH_IMPORT}'", _read(SNAPCRAFT))
        self.assertIn(f"pth_import='{PTH_IMPORT}'", _read(SNAP_COMMON))
        self.assertNotRegex(_read(SNAPCRAFT) + _read(SNAP_COMMON), r"\\nimport _vybench_snap_shim\\n")

    def test_snap_common_uses_helper_and_never_patches_frappe(self):
        text = _read(SNAP_COMMON)
        self.assertIn("lib/vybench/revert_frappe_low_prio_patch.py", text)
        self.assertNotRegex(text, r"\bwrap_try\b")
        self.assertNotIn("<<'PYEOF' 2>/dev/null || true\nimport re", text)

    def test_no_dead_postgres_wrapper_or_pghost(self):
        self.assertFalse(os.path.exists(os.path.join(ROOT, "snap", "local", "bin", "postgres-wrapper")))
        self.assertNotIn("postgres-wrapper", _read(SNAP_COMMON))
        self.assertNotIn("postgres-wrapper", _read(os.path.join(ROOT, "snap", "hooks", "configure")))
        self.assertNotIn("export PGHOST", _read(SNAP_COMMON))

    def test_configure_hook_wiring(self):
        cfg_hook = _read(os.path.join(ROOT, "snap", "hooks", "configure"))
        self.assertIn('daemon_test -f "$CFG"', cfg_hook)
        self.assertIn('repair_materialised_env "$LIVE_BENCH"', cfg_hook)
        self.assertIn('disable_svc "nginx"', cfg_hook)
        self.assertIn('snapctl restart "$SNAP_NAME.nginx"', cfg_hook)

    def test_shim_files_present(self):
        for rel in ("lib/python/sitecustomize.py", "lib/python/_vybench_snap_shim.py",
                    "lib/vybench/revert_frappe_low_prio_patch.py",
                    "lib/vybench/materialise_tree.py",
                    "bin/mariadb", "bin/mariadb-dump"):
            self.assertTrue(os.path.isfile(os.path.join(ROOT, "snap", "local", rel)), rel)

    def test_snapcraft_daemon_reliability_and_socket_isolation(self):
        sc = _read(SNAPCRAFT)
        self.assertNotIn("MYSQL_UNIX_PORT:", sc)
        self.assertIn("compression: lzo", sc)
        self.assertIn("after: [mariadb, redis]", sc)
        self.assertIn("restart-delay: 5s", sc)
        self.assertIn("pyconfig.h", sc)
        self.assertIn("shared-memory:\n    private: true", sc)
        self.assertIn("plugs: [network, network-bind, home, removable-media, shared-memory]", sc)


class ClientIsolationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="vybench-mdb-cli-")
        self.snap = os.path.join(self.tmp, "snap")
        self.common = os.path.join(self.tmp, "common")
        os.makedirs(os.path.join(self.snap, "usr", "bin"))
        os.makedirs(self.common)
        for prog in ("mariadb", "mariadb-dump"):
            target = os.path.join(self.snap, "usr", "bin", prog)
            with open(target, "w") as fh:
                fh.write("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
            os.chmod(target, 0o755)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_cli(self, prog, args):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "SNAP": self.snap}
        return subprocess.run(
            [os.path.join(ROOT, "snap", "local", "bin", prog)] + args,
            env=env, capture_output=True, text=True, check=True,
        ).stdout.splitlines()

    def test_prepends_no_defaults_normally(self):
        for prog in ("mariadb", "mariadb-dump"):
            self.assertEqual(self._run_cli(prog, []), ["--no-defaults"])
            self.assertEqual(self._run_cli(prog, ["-u", "root", "db"]), ["--no-defaults", "-u", "root", "db"])

    def test_preserves_explicit_defaults_flags(self):
        cases = [
            ["--no-defaults", "-u", "root"],
            ["--defaults-file=/tmp/my.cnf", "-u", "root"],
            ["--defaults-file", "/tmp/my.cnf"],
            ["--defaults-extra-file=/tmp/extra.cnf"],
            ["--defaults-group-suffix=_vy", "-e", "SELECT 1"],
            ["--print-defaults"],
        ]
        for prog in ("mariadb", "mariadb-dump"):
            for args in cases:
                with self.subTest(prog=prog, args=args):
                    self.assertEqual(self._run_cli(prog, args), args)

    def test_mysql_unix_port_respects_datastores_env(self):
        for prog in ("mariadb", "mariadb-dump"):
            target = os.path.join(self.snap, "usr", "bin", prog)
            with open(target, "w") as fh:
                fh.write("#!/bin/sh\nprintenv MYSQL_UNIX_PORT || echo UNSET\n")
            os.chmod(target, 0o755)
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                   "SNAP": self.snap, "SNAP_COMMON": self.common}
            # Default (bundled): exports SNAP_COMMON/run/mysql.sock.
            out = subprocess.run([os.path.join(ROOT, "snap", "local", "bin", prog)],
                                 env=env, capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(out, os.path.join(self.common, "run", "mysql.sock"))
            # External: leaves MYSQL_UNIX_PORT unset.
            with open(os.path.join(self.common, "datastores.env"), "w") as fh:
                fh.write("VYBENCH_MARIADB=external\n")
            out2 = subprocess.run([os.path.join(ROOT, "snap", "local", "bin", prog)],
                                  env=env, capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(out2, "UNSET")
            os.unlink(os.path.join(self.common, "datastores.env"))


class MariaDBWrapperFirstBootTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="vybench-mdb-wrap-")
        self.snap = os.path.join(self.tmp, "snap")
        self.common = os.path.join(self.tmp, "common")
        for d in (
            os.path.join(self.snap, "bin"),
            os.path.join(self.snap, "config"),
            os.path.join(self.snap, "usr", "bin"),
            os.path.join(self.snap, "usr", "sbin"),
            os.path.join(self.snap, "opt", "frappe-bench", "env", "bin"),
            os.path.join(self.snap, "opt", "frappe-bench", "sites"),
            os.path.join(self.common),
        ):
            os.makedirs(d, exist_ok=True)
        shutil.copy(os.path.join(ROOT, "snap", "local", "bin", "snap-common.sh"),
                    os.path.join(self.snap, "bin", "snap-common.sh"))
        shutil.copy(os.path.join(ROOT, "snap", "local", "bin", "mariadb-wrapper"),
                    os.path.join(self.snap, "bin", "mariadb-wrapper"))
        shutil.copy(os.path.join(ROOT, "snap", "local", "config", "common_site_config.json"),
                    os.path.join(self.snap, "config", "common_site_config.json"))
        os.symlink(sys.executable, os.path.join(self.snap, "opt", "frappe-bench", "env", "bin", "python3.14"))
        self.log = os.path.join(self.tmp, "invocations.log")
        self._write_stubs()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_stubs(self, fail_bootstrap_daemon=False):
        with open(os.path.join(self.snap, "usr", "bin", "mariadb-install-db"), "w") as fh:
            fh.write(textwrap.dedent(f'''\
                #!/bin/sh
                printf '%s\\n' "install:$(printf '%s' "$*" | tr '\\n' ' ')" >> {self.log!r}
                for a in "$@"; do
                  case "$a" in --datadir=*) mkdir -p "${{a#--datadir=}}/mysql" ;; esac
                done
            '''))
        if fail_bootstrap_daemon:
            mariadbd_body = (
                "#!/bin/sh\n"
                f"printf '%s\\n' \"mariadbd:$(printf '%s' \"$*\" | tr '\\n' ' ')\" >> {self.log!r}\n"
                "exit 1\n"
            )
        else:
            mariadbd_body = textwrap.dedent(f'''\
                #!/bin/sh
                printf '%s\\n' "mariadbd:$(printf '%s' "$*" | tr '\\n' ' ')" >> {self.log!r}
                SOCK=""
                SKIP_NET=0
                for a in "$@"; do
                  case "$a" in
                    --socket=*) SOCK="${{a#--socket=}}" ;;
                    --skip-networking) SKIP_NET=1 ;;
                  esac
                done
                if [ "$SKIP_NET" = "1" ]; then
                  python3 -c 'import os, socket, sys, time
                s = socket.socket(socket.AF_UNIX)
                s.bind(sys.argv[1])
                s.listen(1)
                time.sleep(5)
                ' "$SOCK" &
                  wait $!
                fi
            ''')
        with open(os.path.join(self.snap, "usr", "sbin", "mariadbd"), "w") as fh:
            fh.write(mariadbd_body)
        for tool in ("mariadb", "mariadb-admin"):
            with open(os.path.join(self.snap, "usr", "bin", tool), "w") as fh:
                fh.write(textwrap.dedent(f'''\
                    #!/bin/sh
                    printf '%s\\n' "{tool}:$(printf '%s' "$*" | tr '\\n' ' ')" >> {self.log!r}
                    case "$*" in *shutdown*)
                      SOCK=""
                      PREV_S=0
                      for a in "$@"; do
                        if [ "$PREV_S" = "1" ]; then
                          SOCK="$a"; PREV_S=0; continue
                        fi
                        case "$a" in
                          -S) PREV_S=1 ;;
                          --socket=*) SOCK="${{a#--socket=}}" ;;
                        esac
                      done
                      [ -n "$SOCK" ] && rm -f "$SOCK" 2>/dev/null || true
                    ;; esac
                '''))
        for p in (
            os.path.join(self.snap, "usr", "bin", "mariadb-install-db"),
            os.path.join(self.snap, "usr", "sbin", "mariadbd"),
            os.path.join(self.snap, "usr", "bin", "mariadb"),
            os.path.join(self.snap, "usr", "bin", "mariadb-admin"),
        ):
            os.chmod(p, 0o755)

    def test_first_boot_merges_snap_defaults_before_bootstrap_common(self):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "SNAP": self.snap, "SNAP_COMMON": self.common}
        proc = subprocess.run([os.path.join(self.snap, "bin", "mariadb-wrapper")],
                              env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        cfg_path = os.path.join(self.common, "bench", "sites", "common_site_config.json")
        self.assertTrue(os.path.isfile(cfg_path))
        with open(cfg_path) as fh:
            cfg = json.load(fh)
        for key in ("redis_cache", "redis_queue", "redis_socketio", "db_host", "db_port",
                    "webserver_port", "socketio_port", "root_login", "root_password", "db_socket"):
            self.assertIn(key, cfg, cfg)
        self.assertEqual(cfg["root_login"], "root")
        self.assertEqual(cfg["db_socket"], os.path.join(self.common, "run", "mysql.sock"))
        self.assertEqual(os.stat(cfg_path).st_mode & 0o007, 0)
        pw_path = os.path.join(self.common, "mariadb", "root_password")
        self.assertEqual(os.stat(pw_path).st_mode & 0o007, 0)
        # Every invocation logged must start with --no-defaults, and the
        # generated root password must NEVER appear in command-line argv.
        log_text = _read(self.log)
        self.assertNotIn(cfg["root_password"], log_text)
        lines = log_text.splitlines()
        self.assertEqual(len(lines), 5, lines)
        for line in lines:
            _, args = line.split(":", 1)
            self.assertTrue(args.startswith("--no-defaults "), line)

    def test_bootstrap_daemon_early_exit_fails_fast(self):
        self._write_stubs(fail_bootstrap_daemon=True)
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "SNAP": self.snap, "SNAP_COMMON": self.common}
        proc = subprocess.run([os.path.join(self.snap, "bin", "mariadb-wrapper")],
                              env=env, capture_output=True, text=True, timeout=10)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("bootstrap mariadbd did not open", proc.stderr)


class SnapCommonBehaviorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="vybench-snap-common-")
        self.snap = os.path.join(self.tmp, "snap")
        self.common = os.path.join(self.tmp, "common")
        self.src_bench = os.path.join(self.snap, "opt", "frappe-bench")
        self.live_bench = os.path.join(self.common, "bench")
        for d in (
            os.path.join(self.snap, "bin"),
            os.path.join(self.snap, "config"),
            os.path.join(self.snap, "lib", "python"),
            os.path.join(self.snap, "lib", "vybench"),
            os.path.join(self.snap, "usr", "bin"),
            os.path.join(self.src_bench, "apps", "frappe", "frappe", "commands"),
            os.path.join(self.src_bench, "apps", "erpnext"),
            os.path.join(self.src_bench, "env", "bin"),
            os.path.join(self.src_bench, "env", "lib", "python3.14", "site-packages"),
            os.path.join(self.src_bench, "sites", "assets"),
            self.common,
        ):
            os.makedirs(d, exist_ok=True)
        shutil.copy(os.path.join(ROOT, "snap", "local", "bin", "snap-common.sh"),
                    os.path.join(self.snap, "bin", "snap-common.sh"))
        shutil.copy(os.path.join(ROOT, "snap", "local", "bin", "bench-wrapper"),
                    os.path.join(self.snap, "bin", "bench-wrapper"))
        shutil.copy(os.path.join(ROOT, "snap", "local", "config", "common_site_config.json"),
                    os.path.join(self.snap, "config", "common_site_config.json"))
        shutil.copy(REVERT_PY, os.path.join(self.snap, "lib", "vybench", "revert_frappe_low_prio_patch.py"))
        shutil.copy(MATERIALISE_PY, os.path.join(self.snap, "lib", "vybench", "materialise_tree.py"))
        with open(os.path.join(self.src_bench, "sites", "apps.txt"), "w") as fh:
            fh.write("frappe\nerpnext\n")
        with open(os.path.join(self.src_bench, "Procfile"), "w") as fh:
            fh.write("web: bench serve --port 8000\n")
        os.symlink(sys.executable, os.path.join(self.src_bench, "env", "bin", "python3.14"))
        with open(os.path.join(self.src_bench, "apps", "frappe", "frappe", "commands", "__init__.py"), "w") as fh:
            fh.write(POPEN_DEVELOP)
        if shutil.which("git"):
            frappe_repo = os.path.join(self.src_bench, "apps", "frappe")
            git = ["git", "-C", frappe_repo, "-c", "user.email=t@t", "-c", "user.name=t"]
            subprocess.run(git[:3] + ["init", "-q"], check=True)
            subprocess.run(git + ["add", "-A"], check=True)
            subprocess.run(git + ["commit", "-qm", "init"], check=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_bash(self, script, extra_env=None, prepend_path=None):
        env = {
            "PATH": (prepend_path + ":" if prepend_path else "") + os.environ.get("PATH", "/usr/bin:/bin"),
            "SNAP": self.snap,
            "SNAP_COMMON": self.common,
            "SNAP_INSTANCE_NAME": "vybench",
        }
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", "-c", f"set -euo pipefail\n{script}"],
            env=env, capture_output=True, text=True,
        )

    def test_sources_cleanly_under_set_euo_pipefail_with_minimal_env(self):
        proc = self._run_bash('. "$SNAP/bin/snap-common.sh"\necho "OK:$PYTHONPATH"')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), f"OK:{self.snap}/lib/python")

    def test_strict_snap_root_routes_checks_via_as_daemon_and_preserves_apps(self):
        stub_dir = os.path.join(self.tmp, "stubs")
        os.makedirs(stub_dir)
        log = os.path.join(self.tmp, "setpriv.log")
        # Simulate strict snap running as root (`id -u` == 0), recording every
        # `setpriv` call while passing commands through as current user.
        with open(os.path.join(stub_dir, "id"), "w") as fh:
            fh.write("#!/bin/sh\nif [ \"$1\" = \"-u\" ]; then echo 0; else /usr/bin/id \"$@\"; fi\n")
        with open(os.path.join(stub_dir, "chown"), "w") as fh:
            fh.write("#!/bin/sh\nexit 0\n")
        with open(os.path.join(stub_dir, "snapctl"), "w") as fh:
            fh.write("#!/bin/sh\necho production\n")
        with open(os.path.join(stub_dir, "setpriv"), "w") as fh:
            fh.write(textwrap.dedent(f'''\
                #!/bin/sh
                while [ $# -gt 0 ]; do
                  case "$1" in --reuid=*|--regid=*|--clear-groups) shift ;; *) break ;; esac
                done
                printf '%s\\n' "$*" >> {log!r}
                exec "$@"
            '''))
        for p in os.listdir(stub_dir):
            os.chmod(os.path.join(stub_dir, p), 0o755)

        # Pre-seed a materialised bench with custom apps.txt and root_password.
        shutil.copytree(os.path.join(self.src_bench, "apps"), os.path.join(self.live_bench, "apps"), symlinks=True)
        shutil.copytree(os.path.join(self.src_bench, "env"), os.path.join(self.live_bench, "env"), symlinks=True)
        os.makedirs(os.path.join(self.live_bench, "sites", "assets"))
        with open(os.path.join(self.live_bench, "sites", "apps.txt"), "w") as fh:
            fh.write("frappe\nerpnext\nhrms\n")
        with open(os.path.join(self.live_bench, "sites", "common_site_config.json"), "w") as fh:
            fh.write('{"root_password": "keep-me", "bench_id": "vybench-default"}\n')

        proc = self._run_bash(
            '. "$SNAP/bin/snap-common.sh"\n'
            'echo "BENCH_ROOT=$BENCH_ROOT"\n'
            'bootstrap_common\n',
            prepend_path=stub_dir,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"BENCH_ROOT={self.live_bench}", proc.stdout)
        # apps.txt & common_site_config.json must NOT be clobbered.
        self.assertEqual(_read(os.path.join(self.live_bench, "sites", "apps.txt")), "frappe\nerpnext\nhrms\n")
        self.assertIn("keep-me", _read(os.path.join(self.live_bench, "sites", "common_site_config.json")))
        # No self-loop symlinks created inside real directories.
        for loop in ("apps/apps", "env/env", "sites/assets/assets"):
            self.assertFalse(os.path.lexists(os.path.join(self.live_bench, loop)), loop)
        # Verify daemon_test really went through setpriv and FPM config was seeded.
        self.assertTrue(os.path.isfile(os.path.join(self.common, ".fpm", "config.json")))
        self.assertIn("https://fpm.vyogo.tech", _read(os.path.join(self.common, ".fpm", "config.json")))
        setpriv_calls = _read(log)
        self.assertIn(f"test -d {self.live_bench}/env", setpriv_calls)
        self.assertIn(f"test -f {self.live_bench}/sites/apps.txt", setpriv_calls)

    def test_materialise_and_repair_shebangs_elf_loops_metadata_procfile(self):
        # Populate src_bench env/bin with python scripts, shell script, and ELF binary;
        # and site-packages with .pth, __editable__.py, and direct_url.json.
        bin_dir = os.path.join(self.src_bench, "env", "bin")
        with open(os.path.join(bin_dir, "bench"), "w") as fh:
            fh.write("#!/usr/bin/env python3\nprint('bench')\n")
        with open(os.path.join(bin_dir, "gunicorn"), "w") as fh:
            fh.write("#!/root/parts/frappe-bench/install/usr/bin/python3.14\nprint('g')\n")
        with open(os.path.join(bin_dir, "activate"), "w") as fh:
            fh.write("#!/bin/sh\nexport VENV=1\n")
        uv_bytes = b"\x7fELF" + b"\x00#!/usr/bin/env python3\n" + os.urandom(64)
        with open(os.path.join(bin_dir, "uv"), "wb") as fh:
            fh.write(uv_bytes)
        for p in ("bench", "gunicorn", "activate", "uv"):
            os.chmod(os.path.join(bin_dir, p), 0o755)
        with open(os.path.join(self.src_bench, "env", "pyvenv.cfg"), "w") as fh:
            fh.write("home = /usr/bin\nexecutable = /usr/bin/python3.14\nbase-executable = /usr/bin/python3.14\n")
        sp = os.path.join(self.src_bench, "env", "lib", "python3.14", "site-packages")
        with open(os.path.join(sp, "frappe.pth"), "w") as fh:
            fh.write("/snap/vybench/current/opt/frappe-bench/apps/frappe\n")
        with open(os.path.join(sp, "__editable__.frappe.py"), "w") as fh:
            fh.write("MAPPING = {'frappe': '/snap/vybench/current/opt/frappe-bench/apps/frappe/frappe'}\n")
        with open(os.path.join(sp, "direct_url.json"), "w") as fh:
            fh.write('{"url": "file:///snap/vybench/current/opt/frappe-bench/apps/frappe"}\n')

        # Run materialise_bench, then plant stale self-loops + legacy patch and repair.
        proc = self._run_bash('. "$SNAP/bin/snap-common.sh"\nmaterialise_bench "$LIVE_BENCH"')
        self.assertEqual(proc.returncode, 0, proc.stderr)

        live_bin = os.path.join(self.live_bench, "env", "bin")
        self.assertEqual(_read(os.path.join(live_bin, "bench")).splitlines()[0], f"#!{live_bin}/python3")
        self.assertEqual(_read(os.path.join(live_bin, "gunicorn")).splitlines()[0], f"#!{live_bin}/python3")
        self.assertEqual(_read(os.path.join(live_bin, "activate")).splitlines()[0], "#!/bin/sh")
        with open(os.path.join(live_bin, "uv"), "rb") as fh:
            self.assertEqual(fh.read(), uv_bytes, "ELF binary must not be touched by shebang rewrite")

        live_sp = os.path.join(self.live_bench, "env", "lib", "python3.14", "site-packages")
        self.assertEqual(_read(os.path.join(live_sp, "frappe.pth")).strip(),
                         os.path.join(self.live_bench, "apps", "frappe"))
        self.assertIn(os.path.join(self.live_bench, "apps", "frappe"),
                      _read(os.path.join(live_sp, "__editable__.frappe.py")))
        self.assertIn(os.path.join(self.live_bench, "apps", "frappe"),
                      _read(os.path.join(live_sp, "direct_url.json")))
        self.assertIn(PTH_IMPORT, _read(os.path.join(live_sp, "_vybench_snap.pth")))
        self.assertEqual(_read(os.path.join(self.live_bench, "Procfile")), "web: bench serve --port 8000\n")

        # Now plant stale self-loop symlinks, edit Procfile, and apply legacy patch.
        os.symlink("/snap/vybench/current/opt/frappe-bench/apps",
                   os.path.join(self.live_bench, "apps", "apps"))
        os.symlink("/snap/vybench/current/opt/frappe-bench/env",
                   os.path.join(self.live_bench, "env", "env"))
        with open(os.path.join(self.live_bench, "Procfile"), "w") as fh:
            fh.write("web: custom-dev-server\n")
        cmds_py = os.path.join(self.live_bench, "apps", "frappe", "frappe", "commands", "__init__.py")
        patched_cmds = legacy_patch(_read(cmds_py))
        with open(cmds_py, "w") as fh:
            fh.write(patched_cmds)

        proc2 = self._run_bash('. "$SNAP/bin/snap-common.sh"\nrepair_materialised_env "$LIVE_BENCH"')
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertFalse(os.path.lexists(os.path.join(self.live_bench, "apps", "apps")))
        self.assertFalse(os.path.lexists(os.path.join(self.live_bench, "env", "env")))
        self.assertTrue(os.path.isdir(os.path.join(self.live_bench, "apps", "frappe")))
        self.assertEqual(_read(os.path.join(self.live_bench, "Procfile")), "web: custom-dev-server\n")
        if shutil.which("git"):
            status = subprocess.run(["git", "-C", os.path.join(self.live_bench, "apps", "frappe"),
                                     "status", "--porcelain"], capture_output=True, text=True, check=True).stdout
            self.assertEqual(status, "")

    def test_materialise_bench_atomic_permissions_recovery_and_rollback(self):
        # Seed relative asset symlink, empty file, executable and plain file.
        os.symlink("../../apps/frappe/frappe/public",
                   os.path.join(self.src_bench, "sites", "assets", "frappe"))
        empty_py = os.path.join(self.src_bench, "apps", "erpnext", "__init__.py")
        open(empty_py, "w").close()
        os.chmod(empty_py, 0o644)
        helper_sh = os.path.join(self.src_bench, "apps", "erpnext", "run.sh")
        with open(helper_sh, "w") as fh:
            fh.write("#!/bin/sh\necho ok\n")
        os.chmod(helper_sh, 0o755)
        with open(os.path.join(self.src_bench, "env", "pyvenv.cfg"), "w") as fh:
            fh.write("home = /usr/bin\nexecutable = /usr/bin/python3.14\n")
        sp = os.path.join(self.src_bench, "env", "lib", "python3.14", "site-packages")
        dist_info = os.path.join(sp, "frappe-16.0.0.dist-info")
        os.makedirs(dist_info, exist_ok=True)
        with open(os.path.join(dist_info, "direct_url.json"), "w") as fh:
            fh.write('{"url": "file:///snap/vybench/current/opt/frappe-bench/apps/frappe"}\n')

        # Simulate a half-copied env/ left behind by an interrupted GNU `cp -a`
        # (mode 0700 and missing pyvenv.cfg), plus production symlink for apps/.
        os.makedirs(os.path.join(self.live_bench, "env", "partial"), exist_ok=True)
        os.chmod(os.path.join(self.live_bench, "env"), 0o700)
        os.symlink(os.path.join(self.src_bench, "apps"),
                   os.path.join(self.live_bench, "apps"))
        os.makedirs(os.path.join(self.live_bench, "sites"), exist_ok=True)
        os.symlink(os.path.join(self.src_bench, "sites", "assets"),
                   os.path.join(self.live_bench, "sites", "assets"))

        proc = self._run_bash('. "$SNAP/bin/snap-common.sh"\nmaterialise_bench "$LIVE_BENCH"')
        self.assertEqual(proc.returncode, 0, proc.stderr)

        # Incomplete env/ replaced completely; no staging or backup dirs remain.
        self.assertTrue(os.path.isfile(os.path.join(self.live_bench, "env", "pyvenv.cfg")))
        self.assertFalse(os.path.exists(os.path.join(self.live_bench, "env", "partial")))
        for leftover in os.listdir(self.live_bench):
            self.assertFalse(
                leftover.endswith((".materialising", ".old"))
                or ".vybench-tmp." in leftover
                or ".vybench-old." in leftover,
                leftover,
            )

        # Single-pass modes: ug+rwX,o-rwx (0770 on dirs/executables, 0660 on plain files).
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.live_bench, "apps", "erpnext")).st_mode) & 0o777, 0o770)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.live_bench, "apps", "erpnext", "__init__.py")).st_mode), 0o660)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.live_bench, "apps", "erpnext", "run.sh")).st_mode), 0o770)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.live_bench, "Procfile")).st_mode), 0o660)
        self.assertEqual(
            stat.S_IMODE(os.stat(os.path.join(self.live_bench, "env", "lib", "python3.14",
                                              "site-packages", "_vybench_snap.pth")).st_mode),
            0o660,
        )
        # Relative asset symlink preserved as symlink and dist-info direct_url.json rewritten.
        live_asset = os.path.join(self.live_bench, "sites", "assets", "frappe")
        self.assertTrue(os.path.islink(live_asset))
        self.assertEqual(os.readlink(live_asset), "../../apps/frappe/frappe/public")
        self.assertIn(
            os.path.join(self.live_bench, "apps", "frappe"),
            _read(os.path.join(self.live_bench, "env", "lib", "python3.14", "site-packages",
                               "frappe-16.0.0.dist-info", "direct_url.json")),
        )

        # Atomicity on copy failure: if a source file cannot be read, the existing
        # symlink target must remain untouched and staging directory cleaned up.
        if os.geteuid() != 0:
            bad_src = os.path.join(self.tmp, "bad-src")
            os.makedirs(bad_src)
            secret = os.path.join(bad_src, "unreadable.txt")
            with open(secret, "w") as fh:
                fh.write("nope")
            os.chmod(secret, 0o000)
            try:
                target_link = os.path.join(self.live_bench, "keep-link")
                os.symlink(os.path.join(self.src_bench, "apps"), target_link)
                fail_proc = self._run_bash(
                    f'. "$SNAP/bin/snap-common.sh"\n_vb_atomic_materialise_tree {bad_src!r} {target_link!r}'
                )
            finally:
                os.chmod(secret, 0o600)
            self.assertNotEqual(fail_proc.returncode, 0)
            self.assertTrue(os.path.islink(target_link))
            for leftover in os.listdir(self.live_bench):
                self.assertFalse(leftover.startswith(".keep-link."), leftover)

    def test_materialise_apps_links_node_modules_packages_and_keeps_writable_surfaces(self):
        # Populate apps/frappe/node_modules with top-level pkg, @scoped pkg,
        # .bin symlink, .vite-temp dir, and .yarn-integrity file.
        nm = os.path.join(self.src_bench, "apps", "frappe", "node_modules")
        os.makedirs(os.path.join(nm, "esbuild", "bin"), exist_ok=True)
        with open(os.path.join(nm, "esbuild", "package.json"), "w") as fh:
            fh.write('{"name": "esbuild"}\n')
        os.makedirs(os.path.join(nm, "@vue", "compiler-sfc"), exist_ok=True)
        with open(os.path.join(nm, "@vue", "compiler-sfc", "index.js"), "w") as fh:
            fh.write("module.exports = {};\n")
        os.makedirs(os.path.join(nm, ".bin"), exist_ok=True)
        os.symlink("../esbuild/bin/esbuild", os.path.join(nm, ".bin", "esbuild"))
        os.makedirs(os.path.join(nm, ".vite-temp"), exist_ok=True)
        with open(os.path.join(nm, ".vite-temp", "cfg.mjs"), "w") as fh:
            fh.write("export default {};\n")
        with open(os.path.join(nm, ".yarn-integrity"), "w") as fh:
            fh.write('{"topLevelPatterns": []}\n')

        # Plant stale staging dir to ensure clean_stale_staging removes it.
        os.makedirs(os.path.join(self.live_bench, ".apps.vybench-tmp.999999"), exist_ok=True)

        proc = self._run_bash('. "$SNAP/bin/snap-common.sh"\nmaterialise_bench "$LIVE_BENCH"')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.live_bench, ".apps.vybench-tmp.999999")))

        live_nm = os.path.join(self.live_bench, "apps", "frappe", "node_modules")
        # node_modules, @vue, .bin, .vite-temp are real writable directories; .yarn-integrity is a real file.
        for real_dir in (live_nm, os.path.join(live_nm, "@vue"),
                         os.path.join(live_nm, ".bin"), os.path.join(live_nm, ".vite-temp")):
            self.assertTrue(os.path.isdir(real_dir), real_dir)
            self.assertFalse(os.path.islink(real_dir), real_dir)
        self.assertFalse(os.path.islink(os.path.join(live_nm, ".yarn-integrity")))
        self.assertTrue(os.path.islink(os.path.join(live_nm, ".bin", "esbuild")))

        # Top-level and @scoped packages are symlinks into squashfs src_bench.
        self.assertTrue(os.path.islink(os.path.join(live_nm, "esbuild")))
        self.assertEqual(os.readlink(os.path.join(live_nm, "esbuild")),
                         os.path.join(nm, "esbuild"))
        self.assertTrue(os.path.islink(os.path.join(live_nm, "@vue", "compiler-sfc")))
        self.assertEqual(os.readlink(os.path.join(live_nm, "@vue", "compiler-sfc")),
                         os.path.join(nm, "@vue", "compiler-sfc"))

        # Helper fallback when copy_file_range raises EPERM (e.g. strict seccomp).
        mod = _load(MATERIALISE_PY, "materialise_tree_test")
        orig_cfr = getattr(mod.os, "copy_file_range", None)
        mod._USE_CFR = True

        def _deny_cfr(*_a, **_kw):
            raise PermissionError(1, "Operation not permitted")

        try:
            mod.os.copy_file_range = _deny_cfr
            cfr_src = os.path.join(self.tmp, "cfr-src")
            cfr_dst = os.path.join(self.tmp, "cfr-dst")
            os.makedirs(cfr_src)
            payload = b"hello-seccomp-fallback\n" * 100
            with open(os.path.join(cfr_src, "data.bin"), "wb") as fh:
                fh.write(payload)
            mod.materialise_tree("real", cfr_src, cfr_src, cfr_dst)
            with open(os.path.join(cfr_dst, "data.bin"), "rb") as fh:
                self.assertEqual(fh.read(), payload)
        finally:
            if orig_cfr is not None:
                mod.os.copy_file_range = orig_cfr

        # kind="env" keeps directories, bin scripts, .pth, and .dist-info real/writable
        # while symlinking read-only site-packages library files and bin/uv.
        env_src = os.path.join(self.tmp, "env-src")
        env_dst = os.path.join(self.tmp, "env-dst")
        os.makedirs(os.path.join(env_src, "bin"))
        sp_src = os.path.join(env_src, "lib", "python3.14", "site-packages")
        os.makedirs(os.path.join(sp_src, "demo_lib", "__pycache__"))
        os.makedirs(os.path.join(sp_src, "demo_lib-1.0.dist-info"))
        with open(os.path.join(env_src, "pyvenv.cfg"), "w") as fh:
            fh.write("home = /usr/bin\n")
        with open(os.path.join(env_src, "bin", "pip"), "w") as fh:
            fh.write("#!/usr/bin/python3\n")
        with open(os.path.join(env_src, "bin", "uv"), "wb") as fh:
            fh.write(b"\x7fELFuv")
        with open(os.path.join(sp_src, "demo.pth"), "w") as fh:
            fh.write("/opt/demo\n")
        with open(os.path.join(sp_src, "demo_lib", "__init__.py"), "w") as fh:
            fh.write("X = 1\n")
        with open(os.path.join(sp_src, "demo_lib-1.0.dist-info", "RECORD"), "w") as fh:
            fh.write("demo_lib/__init__.py,,\n")
        mod.materialise_tree("env", env_src, env_src, env_dst)
        sp_dst = os.path.join(env_dst, "lib", "python3.14", "site-packages")
        self.assertFalse(os.path.islink(os.path.join(env_dst, "pyvenv.cfg")))
        self.assertFalse(os.path.islink(os.path.join(env_dst, "bin", "pip")))
        self.assertTrue(os.path.islink(os.path.join(env_dst, "bin", "uv")))
        self.assertFalse(os.path.islink(os.path.join(sp_dst, "demo.pth")))
        self.assertFalse(os.path.islink(os.path.join(sp_dst, "demo_lib")))
        self.assertFalse(os.path.islink(os.path.join(sp_dst, "demo_lib", "__pycache__")))
        self.assertFalse(os.path.islink(os.path.join(sp_dst, "demo_lib-1.0.dist-info", "RECORD")))
        self.assertTrue(os.path.islink(os.path.join(sp_dst, "demo_lib", "__init__.py")))

    def test_mysql_unix_port_cleared_for_postgres(self):
        os.makedirs(os.path.join(self.live_bench, "sites"), exist_ok=True)
        with open(os.path.join(self.live_bench, "sites", "common_site_config.json"), "w") as fh:
            fh.write('{"db_type": "postgres"}\n')
        proc = self._run_bash(
            '. "$SNAP/bin/snap-common.sh"\necho "SOCK=${MYSQL_UNIX_PORT:-UNSET};PGHOST=${PGHOST:-UNSET}"',
            extra_env={"MYSQL_UNIX_PORT": "/stale/mysql.sock"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "SOCK=UNSET;PGHOST=UNSET")

        # Also via bench-wrapper when active bench is MariaDB, passing --db-type postgres.
        with open(os.path.join(self.live_bench, "sites", "common_site_config.json"), "w") as fh:
            fh.write('{"db_type": "mariadb"}\n')
        os.makedirs(os.path.join(self.live_bench, "apps"), exist_ok=True)
        os.makedirs(os.path.join(self.live_bench, "logs"), exist_ok=True)
        os.makedirs(os.path.join(self.live_bench, "config", "pids"), exist_ok=True)
        os.makedirs(os.path.join(self.live_bench, "env", "bin"), exist_ok=True)
        with open(os.path.join(self.live_bench, "env", "bin", "python3.14"), "w") as fh:
            fh.write("#!/bin/sh\nprintenv MYSQL_UNIX_PORT || echo UNSET\n")
        with open(os.path.join(self.live_bench, "env", "bin", "bench"), "w") as fh:
            fh.write("#!/bin/sh\nexit 0\n")
        os.chmod(os.path.join(self.live_bench, "env", "bin", "python3.14"), 0o755)
        os.chmod(os.path.join(self.live_bench, "env", "bin", "bench"), 0o755)

        for args in (["new-site", "pg.localhost", "--db-type", "postgres"],
                     ["new-site", "pg.localhost", "--db-type=postgres"]):
            with self.subTest(args=args):
                proc = subprocess.run(
                    [os.path.join(self.snap, "bin", "bench-wrapper")] + args,
                    env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                         "SNAP": self.snap, "SNAP_COMMON": self.common,
                         "SNAP_INSTANCE_NAME": "vybench"},
                    capture_output=True, text=True,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.strip(), "UNSET")

    def test_export_user_runtime_dirs_confines_host_xdg(self):
        user_common = os.path.join(self.tmp, "user_common")
        os.makedirs(user_common)
        proc = self._run_bash(
            '. "$SNAP/bin/snap-common.sh"\n'
            'export_user_runtime_dirs\n'
            'printf "%s|%s|%s|%s\\n" "$XDG_CACHE_HOME" "$XDG_CONFIG_HOME" "$UV_CACHE_DIR" "$PIP_CACHE_DIR"\n',
            extra_env={
                "SNAP_USER_COMMON": user_common,
                "XDG_CACHE_HOME": "/home/alice/.cache",
                "XDG_CONFIG_HOME": "/home/alice/.config",
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            proc.stdout.strip(),
            f"{user_common}/.cache|{user_common}/.config|{user_common}/.cache/uv|{user_common}/.cache/pip",
        )
        # Paths already inside /tmp or SNAP_USER_COMMON are preserved.
        proc2 = self._run_bash(
            '. "$SNAP/bin/snap-common.sh"\n'
            'export_user_runtime_dirs\n'
            'printf "%s\\n" "$XDG_CACHE_HOME"\n',
            extra_env={"SNAP_USER_COMMON": user_common, "XDG_CACHE_HOME": f"{user_common}/custom"},
        )
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertEqual(proc2.stdout.strip(), f"{user_common}/custom")

    def test_repair_preserves_python312_bench(self):
        b = os.path.join(self.common, "bench-v15")
        bin_dir = os.path.join(b, "env", "bin")
        sp_312 = os.path.join(b, "env", "lib", "python3.12", "site-packages")
        os.makedirs(bin_dir)
        os.makedirs(sp_312)
        os.makedirs(os.path.join(b, "sites"))
        os.makedirs(os.path.join(b, "apps"))
        with open(os.path.join(bin_dir, "python3.12"), "w") as fh:
            fh.write("#!/bin/sh\necho py312\n")
        os.chmod(os.path.join(bin_dir, "python3.12"), 0o755)
        os.symlink("python3.12", os.path.join(bin_dir, "python3"))
        os.symlink("python3.12", os.path.join(bin_dir, "python"))
        pyvenv = os.path.join(b, "env", "pyvenv.cfg")
        with open(pyvenv, "w") as fh:
            fh.write("home = /usr/bin\nexecutable = /usr/bin/python3.12\nbase-executable = /usr/bin/python3.12\n")
        with open(os.path.join(bin_dir, "bench"), "w") as fh:
            fh.write("#!/usr/bin/env python3\nprint('v15')\n")
        os.chmod(os.path.join(bin_dir, "bench"), 0o755)

        proc = self._run_bash(
            '. "$SNAP/bin/snap-common.sh"\n'
            f'repair_materialised_env "{b}"\n'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(os.path.lexists(os.path.join(bin_dir, "python3.14")))
        self.assertEqual(os.readlink(os.path.join(bin_dir, "python3")), "python3.12")
        self.assertEqual(os.readlink(os.path.join(bin_dir, "python")), "python3.12")
        self.assertIn("python3.12", _read(pyvenv))
        self.assertNotIn("python3.14", _read(pyvenv))
        self.assertEqual(_read(os.path.join(bin_dir, "bench")).splitlines()[0], f"#!{bin_dir}/python3")
        self.assertIn(PTH_IMPORT, _read(os.path.join(sp_312, "_vybench_snap.pth")))

    def _id_stub(self, db_groups, session_groups):
        stub_dir = os.path.join(self.tmp, "idstub")
        os.makedirs(stub_dir, exist_ok=True)
        with open(os.path.join(stub_dir, "id"), "w") as fh:
            fh.write(textwrap.dedent(f'''\
                #!/bin/sh
                case "$*" in
                  -u) echo 1000 ;;
                  -un) echo alice ;;
                  "-nG alice") echo "{db_groups}" ;;
                  -nG) echo "{session_groups}" ;;
                  *) /usr/bin/id "$@" ;;
                esac
            '''))
        os.chmod(os.path.join(stub_dir, "id"), 0o755)
        return stub_dir

    def _readonly_sites(self):
        sites = os.path.join(self.live_bench, "sites")
        os.makedirs(sites, exist_ok=True)
        os.chmod(sites, 0o555)

        def _restore():
            if os.path.isdir(sites):
                os.chmod(sites, 0o755)
        self.addCleanup(_restore)

    def test_require_bench_access_detects_stale_login_session(self):
        if os.geteuid() == 0:
            self.skipTest("root can always write; access check is a no-op")
        self._readonly_sites()
        stub = self._id_stub("alice snap_daemon", "alice")
        proc = self._run_bash('. "$SNAP/bin/snap-common.sh"\nrequire_bench_access new-site x',
                              prepend_path=stub)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("this login session started", proc.stderr)
        self.assertIn("newgrp snap_daemon", proc.stderr)
        self.assertNotIn("usermod", proc.stderr)

    def test_require_bench_access_not_member_points_at_fix_and_installer(self):
        if os.geteuid() == 0:
            self.skipTest("root can always write; access check is a no-op")
        self._readonly_sites()
        stub = self._id_stub("alice", "alice")
        proc = self._run_bash('. "$SNAP/bin/snap-common.sh"\nrequire_bench_access new-site x',
                              prepend_path=stub)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("sudo usermod -aG snap_daemon alice && newgrp snap_daemon", proc.stderr)
        self.assertIn("sudo vybench.bench new-site x", proc.stderr)
        self.assertIn("scripts/install-snap.sh", proc.stderr)

    def _guard(self, args, extra_env=None):
        return self._run_bash(
            '. "$SNAP/bin/snap-common.sh"\nrequire_writable_bench ' + " ".join(args),
            extra_env=extra_env,
        )

    def test_require_writable_bench_blocks_dev_commands_on_linked_bench(self):
        # Production layout: apps/ and env/ link the read-only squashfs.
        os.makedirs(os.path.join(self.live_bench, "sites"))
        os.symlink(os.path.join(self.src_bench, "apps"), os.path.join(self.live_bench, "apps"))
        os.symlink(os.path.join(self.src_bench, "env"), os.path.join(self.live_bench, "env"))
        for args in (["get-app", "hrms"], ["new-app", "x"], ["--site", "a.localhost", "build"],
                     ["build", "--app", "frappe"], ["pip", "install", "x"], ["watch"],
                     ["switch-to-branch", "develop"], ["remove-app", "hrms"],
                     ["setup", "requirements"], ["--verbose", "get-app", "hrms"]):
            with self.subTest(args=args):
                proc = self._guard(args)
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn("sudo snap set vybench mode=developer", proc.stderr)
                self.assertNotIn("snap refresh", proc.stderr)
        proc = self._guard(["update"])
        self.assertEqual(proc.returncode, 1)
        self.assertIn("sudo snap refresh vybench", proc.stderr)
        # Everything that only touches sites/ keeps working in production.
        for args in (["new-site", "a.localhost"], ["--site", "a.localhost", "migrate"],
                     ["--site", "build", "migrate"], ["setup", "nginx"], ["backup"],
                     ["--site", "a.localhost", "install-app", "hrms"], ["version"]):
            with self.subTest(args=args):
                self.assertEqual(self._guard(args).returncode, 0)
        # Escape hatch.
        proc = self._guard(["get-app", "hrms"], extra_env={"VYBENCH_SKIP_WRITABLE_CHECK": "1"})
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_require_writable_bench_allows_materialised_bench(self):
        os.makedirs(os.path.join(self.live_bench, "sites"))
        shutil.copytree(os.path.join(self.src_bench, "apps"), os.path.join(self.live_bench, "apps"), symlinks=True)
        shutil.copytree(os.path.join(self.src_bench, "env"), os.path.join(self.live_bench, "env"), symlinks=True)
        for args in (["get-app", "hrms"], ["build"], ["update"], ["setup", "requirements"]):
            with self.subTest(args=args):
                proc = self._guard(args)
                self.assertEqual(proc.returncode, 0, proc.stderr)


INSTALLER = os.path.join(ROOT, "scripts", "install-snap.sh")


class InstallerTests(unittest.TestCase):
    """scripts/install-snap.sh against stubbed snap/sudo/usermod/id."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="vybench-installer-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.stubs = os.path.join(self.tmp, "stubs")
        self.state = os.path.join(self.tmp, "state")
        self.log = os.path.join(self.tmp, "calls.log")
        os.makedirs(self.stubs)
        os.makedirs(self.state)
        open(self.log, "w").close()
        stubs = {
            # State files: installed, aliases (snap aliases output body), mode.
            "snap": f'''\
                #!/bin/sh
                S={self.state!r}
                case "$1" in
                  list) [ -f "$S/installed" ] ;;
                  aliases) printf 'Command  Alias  Notes\\n'; cat "$S/aliases" 2>/dev/null; exit 0 ;;
                  get) cat "$S/$3" 2>/dev/null || exit 1 ;;
                  *) echo "snap $*" >> {self.log!r} ;;
                esac
            ''',
            "sudo": f'''\
                #!/bin/sh
                printf 'sudo ' >> {self.log!r}
                exec "$@"
            ''',
            "usermod": f'''\
                #!/bin/sh
                echo "usermod $*" >> {self.log!r}
            ''',
            "getent": '''\
                #!/bin/sh
                [ "$1 $2" = "group snap_daemon" ]
            ''',
            "id": f'''\
                #!/bin/sh
                S={self.state!r}
                case "$*" in
                  -u) echo 1000 ;;
                  -un) echo alice ;;
                  alice) echo "uid=1000(alice)" ;;
                  "-nG alice") cat "$S/db_groups" 2>/dev/null || echo alice ;;
                  -nG) cat "$S/session_groups" 2>/dev/null || echo alice ;;
                  *) exit 1 ;;
                esac
            ''',
        }
        for name, body in stubs.items():
            path = os.path.join(self.stubs, name)
            with open(path, "w") as fh:
                fh.write(textwrap.dedent(body))
            os.chmod(path, 0o755)
        self.shell = shutil.which("dash") or "sh"

    def _set(self, name, value):
        with open(os.path.join(self.state, name), "w") as fh:
            fh.write(value)

    def _run(self, *args, extra_path=None):
        path = self.stubs + (":" + extra_path if extra_path else "") + ":/usr/bin:/bin"
        proc = subprocess.run([self.shell, INSTALLER, *args],
                              env={"PATH": path, "HOME": self.tmp},
                              capture_output=True, text=True, timeout=30)
        return proc, _read(self.log).splitlines()

    def test_fresh_install_does_all_setup(self):
        proc, calls = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(calls, [
            "sudo snap install vybench --channel=stable",
            "sudo snap alias vybench.bench bench",
            "sudo snap alias vybench.fpm fpm",
            "sudo snap alias vybench.tui vybench-tui",
            "sudo usermod -aG snap_daemon alice",
        ])
        self.assertIn("newgrp snap_daemon", proc.stdout)
        self.assertIn("sudo snap set vybench mode=developer", proc.stdout)  # hint only

    def test_dev_flag_switches_mode_and_hints_bench_start(self):
        proc, calls = self._run("--dev", "--channel", "edge")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("sudo snap install vybench --channel=edge", calls)
        self.assertEqual(calls[-1], "sudo snap set vybench mode=developer")
        self.assertIn("bench start", proc.stdout)

    def test_rerun_is_idempotent(self):
        self._set("installed", "")
        self._set("aliases", "vybench.bench  bench  manual\nvybench.fpm  fpm  manual\n"
                             "vybench.tui  vybench-tui  manual\n")
        self._set("db_groups", "alice snap_daemon")
        self._set("session_groups", "alice snap_daemon")
        self._set("mode", "developer")
        proc, calls = self._run("--dev")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(calls, [])
        self.assertNotIn("IMPORTANT", proc.stdout)

    def test_member_in_db_but_stale_session_still_told_to_relogin(self):
        self._set("installed", "")
        self._set("db_groups", "alice snap_daemon")
        proc, calls = self._run("--no-alias")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(calls, [])
        self.assertIn("newgrp snap_daemon", proc.stdout)
        self.assertIn("vybench.bench new-site", proc.stdout)

    def test_dry_run_changes_nothing(self):
        proc, calls = self._run("--dev", "--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(calls, [])
        self.assertIn("+ sudo snap install vybench --channel=stable", proc.stdout)
        self.assertIn("+ sudo usermod -aG snap_daemon alice", proc.stdout)
        self.assertIn("+ sudo snap set vybench mode=developer", proc.stdout)

    def test_snap_file_installs_dangerous_even_when_installed(self):
        self._set("installed", "")
        snap_file = os.path.join(self.tmp, "vybench_1_amd64.snap")
        open(snap_file, "w").close()
        proc, calls = self._run("--snap-file", snap_file, "--no-alias", "--no-group")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(calls, [f"sudo snap install --dangerous {snap_file}"])

    def test_warns_when_pip_bench_shadows_alias(self):
        shadow = os.path.join(self.tmp, "localbin")
        os.makedirs(shadow)
        with open(os.path.join(shadow, "bench"), "w") as fh:
            fh.write("#!/bin/sh\n")
        os.chmod(os.path.join(shadow, "bench"), 0o755)
        proc, _ = self._run("--no-group", extra_path=shadow)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"'bench' on your PATH is {shadow}/bench", proc.stderr)

    def test_rejects_unknown_option(self):
        proc, calls = self._run("--bogus")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("unknown option", proc.stderr)
        self.assertEqual(calls, [])

    def test_skip_datastores_on_fresh_install_purges_initial_datadirs(self):
        proc, calls = self._run("--no-mariadb", "--no-redis", "--no-alias", "--no-group")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(calls, [
            "sudo snap install vybench --channel=stable",
            "sudo snap set vybench mariadb.provider=none redis.provider=none",
            "sudo snap set vybench mariadb.purge=true",
            "sudo snap set vybench redis.purge=true",
        ])
        self.assertIn("MariaDB=none  Redis=none", proc.stdout)
        self.assertIn("services stay off", proc.stdout)

    def test_external_db_and_redis_flags_imply_external_and_purge_fresh(self):
        proc, calls = self._run(
            "--db-host", "db.lan", "--db-port", "3307",
            "--redis-url", "redis://cache.lan:6380",
            "--no-alias", "--no-group",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(calls, [
            "sudo snap install vybench --channel=stable",
            "sudo snap set vybench mariadb.provider=external mariadb.host=db.lan "
            "mariadb.port=3307 redis.provider=external redis.url=redis://cache.lan:6380",
            "sudo snap set vybench mariadb.purge=true",
            "sudo snap set vybench redis.purge=true",
        ])
        self.assertIn("External MariaDB:", proc.stdout)

    def test_rerun_with_no_mariadb_on_existing_install_does_not_auto_purge(self):
        self._set("installed", "")
        proc, calls = self._run("--no-mariadb", "--no-alias", "--no-group")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(calls, ["sudo snap set vybench mariadb.provider=none"])

    def test_rejects_conflicting_or_bad_datastore_flags(self):
        for bad_args in (
            ("--mariadb", "bundled", "--db-host", "db.lan"),
            ("--redis", "none", "--redis-url", "redis://x:6379"),
            ("--mariadb", "postgres"),
            ("--db-host", "bad host"),
        ):
            with self.subTest(bad_args=bad_args):
                proc, calls = self._run(*bad_args)
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(calls, [])


class DatastoreComponentTests(unittest.TestCase):
    """End-to-end behavioural tests of MariaDB & Redis component modelling."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="vybench-datastores-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.snap = os.path.join(self.tmp, "snap")
        self.common = os.path.join(self.tmp, "common")
        self.stubs = os.path.join(self.tmp, "stubs")
        self.cfg_dir = os.path.join(self.tmp, "snapctl-cfg")
        self.svc_state = os.path.join(self.tmp, "svc-state")
        self.svc_log = os.path.join(self.tmp, "svc.log")
        self.src_bench = os.path.join(self.snap, "opt", "frappe-bench")
        self.live_bench = os.path.join(self.common, "bench")
        for d in (
            os.path.join(self.snap, "bin"),
            os.path.join(self.snap, "config"),
            os.path.join(self.snap, "hooks"),
            os.path.join(self.snap, "lib", "python"),
            os.path.join(self.snap, "lib", "vybench"),
            os.path.join(self.src_bench, "apps", "frappe"),
            os.path.join(self.src_bench, "env", "bin"),
            os.path.join(self.src_bench, "sites", "assets"),
            os.path.join(self.common, "mariadb"),
            os.path.join(self.common, "redis"),
            os.path.join(self.common, "run"),
            self.stubs,
            self.cfg_dir,
            self.svc_state,
        ):
            os.makedirs(d, exist_ok=True)
        for name in ("snap-common.sh", "bench-wrapper", "mariadb-wrapper", "redis-wrapper"):
            shutil.copy(os.path.join(ROOT, "snap", "local", "bin", name),
                        os.path.join(self.snap, "bin", name))
        shutil.copy(os.path.join(ROOT, "snap", "hooks", "configure"),
                    os.path.join(self.snap, "hooks", "configure"))
        shutil.copy(os.path.join(ROOT, "snap", "local", "config", "common_site_config.json"),
                    os.path.join(self.snap, "config", "common_site_config.json"))
        shutil.copy(REVERT_PY, os.path.join(self.snap, "lib", "vybench", "revert_frappe_low_prio_patch.py"))
        shutil.copy(MATERIALISE_PY, os.path.join(self.snap, "lib", "vybench", "materialise_tree.py"))
        with open(os.path.join(self.src_bench, "sites", "apps.txt"), "w") as fh:
            fh.write("frappe\n")
        os.symlink(sys.executable, os.path.join(self.src_bench, "env", "bin", "python3.14"))
        os.symlink(sys.executable, os.path.join(self.src_bench, "env", "bin", "python3"))
        with open(os.path.join(self.src_bench, "env", "bin", "bench"), "w") as fh:
            fh.write("#!/bin/sh\nexit 0\n")
        os.chmod(os.path.join(self.src_bench, "env", "bin", "bench"), 0o755)

        # Stateful snapctl stub: stores keys in self.cfg_dir and tracks service
        # enabled/active state in self.svc_state.
        snapctl_path = os.path.join(self.stubs, "snapctl")
        with open(snapctl_path, "w") as fh:
            fh.write(textwrap.dedent(f'''\
                #!/bin/sh
                CFG={self.cfg_dir!r}
                SVC={self.svc_state!r}
                LOG={self.svc_log!r}
                cmd="$1"; shift
                case "$cmd" in
                  get)
                    [ -f "$CFG/$1" ] && cat "$CFG/$1"
                    ;;
                  set)
                    for kv in "$@"; do
                      k="${{kv%%=*}}"; v="${{kv#*=}}"
                      printf '%s' "$v" > "$CFG/$k"
                    done
                    ;;
                  unset)
                    for k in "$@"; do rm -f "$CFG/$k"; done
                    ;;
                  start|stop|restart)
                    echo "$cmd $*" >> "$LOG"
                    for a in "$@"; do
                      case "$a" in -*) continue ;; esac
                      if [ "$cmd" = "start" ]; then echo active > "$SVC/$a"
                      elif [ "$cmd" = "stop" ]; then echo inactive > "$SVC/$a"
                      fi
                    done
                    ;;
                  services)
                    printf 'Service          Startup  Current  Notes\\n'
                    st="$(cat "$SVC/$1" 2>/dev/null || echo inactive)"
                    printf '%-16s enabled  %-8s -\\n' "$1" "$st"
                    ;;
                esac
            '''))
        os.chmod(snapctl_path, 0o755)
        # Stub chgrp so non-root test runs don't warn on snap_daemon group.
        chgrp_path = os.path.join(self.stubs, "chgrp")
        with open(chgrp_path, "w") as fh:
            fh.write("#!/bin/sh\nexit 0\n")
        os.chmod(chgrp_path, 0o755)

    def _set_cfg(self, **pairs):
        for k, v in pairs.items():
            p = os.path.join(self.cfg_dir, k)
            if v is None:
                if os.path.exists(p):
                    os.unlink(p)
            else:
                with open(p, "w") as fh:
                    fh.write(str(v))

    def _get_cfg(self, key):
        p = os.path.join(self.cfg_dir, key)
        return _read(p) if os.path.exists(p) else None

    def _set_svc(self, svc, state):
        with open(os.path.join(self.svc_state, f"vybench.{svc}"), "w") as fh:
            fh.write(state + "\n")

    def _run_configure(self):
        if os.path.exists(self.svc_log):
            os.unlink(self.svc_log)
        env = {
            "PATH": self.stubs + ":" + os.environ.get("PATH", "/usr/bin:/bin"),
            "SNAP": self.snap,
            "SNAP_COMMON": self.common,
            "SNAP_INSTANCE_NAME": "vybench",
        }
        proc = subprocess.run([os.path.join(self.snap, "hooks", "configure")],
                              env=env, capture_output=True, text=True, timeout=30)
        log = _read(self.svc_log).splitlines() if os.path.exists(self.svc_log) else []
        return proc, log

    def _bench_cfg(self):
        with open(os.path.join(self.live_bench, "sites", "common_site_config.json")) as fh:
            return json.load(fh)

    def test_default_configure_enables_stack_and_preserves_upgrade_config(self):
        # Pre-existing bench config from an older release (no vybench_datastores).
        os.makedirs(os.path.join(self.live_bench, "sites"), exist_ok=True)
        pre = {"db_host": "custom.local", "db_port": 3307, "root_password": "keep", "developer_mode": 0}
        with open(os.path.join(self.live_bench, "sites", "common_site_config.json"), "w") as fh:
            json.dump(pre, fh)
        proc, log = self._run_configure()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("start --enable vybench.mariadb", log)
        self.assertIn("start --enable vybench.redis", log)
        self.assertIn("start --enable vybench.web", log)
        # Existing upgrade config untouched under all-default settings.
        self.assertEqual(self._bench_cfg(), pre)
        # datastores.env written with 0640 permissions.
        st = os.stat(os.path.join(self.common, "datastores.env"))
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o640)

    def test_dependency_model_none_disables_app_tier_except_postgres_without_mariadb(self):
        self._set_cfg(**{"mariadb.provider": "none", "nginx": "true"})
        proc, log = self._run_configure()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("stop --disable vybench.mariadb", log)
        self.assertIn("start --enable vybench.redis", log)
        self.assertIn("stop --disable vybench.web", log)
        self.assertIn("stop --disable vybench.worker", log)
        self.assertIn("stop --disable vybench.nginx", log)
        self.assertNotIn("start --enable vybench.web", log)

        # A PostgreSQL bench does NOT depend on MariaDB, so APP runs when Redis is present.
        cfg_path = os.path.join(self.live_bench, "sites", "common_site_config.json")
        with open(cfg_path, "w") as fh:
            json.dump({"db_type": "postgres", "db_host": "pg.lan", "db_port": 5432}, fh)
        proc, log = self._run_configure()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("stop --disable vybench.mariadb", log)
        self.assertIn("start --enable vybench.web", log)
        self.assertIn("start --enable vybench.nginx", log)
        # Postgres db_* settings untouched.
        self.assertEqual(self._bench_cfg()["db_host"], "pg.lan")
        self.assertEqual(self._bench_cfg()["db_port"], 5432)

        # Removing Redis stops APP even on a PostgreSQL bench.
        self._set_cfg(**{"redis.provider": "none"})
        proc, log = self._run_configure()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("stop --disable vybench.redis", log)
        self.assertIn("stop --disable vybench.web", log)

    def test_external_switch_updates_config_recycles_workers_and_preserves_hand_edits(self):
        # Seed bundled state + bundled root_password.
        with open(os.path.join(self.common, "mariadb", "root_password"), "w") as fh:
            fh.write("bundled-secret\n")
        os.makedirs(os.path.join(self.live_bench, "sites"), exist_ok=True)
        with open(os.path.join(self.live_bench, "sites", "common_site_config.json"), "w") as fh:
            json.dump({
                "db_host": "127.0.0.1", "db_port": 3306,
                "db_socket": os.path.join(self.common, "run", "mysql.sock"),
                "root_password": "bundled-secret",
                "redis_cache": "redis://127.0.0.1:6379",
                "redis_queue": "redis://127.0.0.1:6379",
                "redis_socketio": "redis://127.0.0.1:6379",
            }, fh)
        self.assertEqual(self._run_configure()[0].returncode, 0)

        # Switch both to external (separate cache & queue Redis URLs).
        self._set_cfg(**{
            "mariadb.provider": "external",
            "mariadb.host": "db.internal",
            "mariadb.port": "3307",
            "redis.provider": "external",
            "redis.cache-url": "redis://cache.internal:6379/0",
            "redis.queue-url": "redis://queue.internal:6379/1",
        })
        proc, log = self._run_configure()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("stop --disable vybench.mariadb", log)
        self.assertIn("stop --disable vybench.redis", log)
        self.assertIn("start --enable vybench.web", log)
        self.assertIn("restart vybench.worker", log)
        cfg = self._bench_cfg()
        self.assertEqual(cfg["db_host"], "db.internal")
        self.assertEqual(cfg["db_port"], 3307)
        self.assertNotIn("db_socket", cfg)
        self.assertNotIn("root_password", cfg)
        self.assertEqual(cfg["redis_cache"], "redis://cache.internal:6379/0")
        self.assertEqual(cfg["redis_queue"], "redis://queue.internal:6379/1")
        self.assertEqual(cfg["redis_socketio"], "redis://queue.internal:6379/1")

        # Hand-edit redis_cache & root_password; an unrelated configure must keep them.
        cfg["redis_cache"] = "rediss://:pw@cache.internal:6380/0"
        cfg["root_password"] = "ext-pw"
        with open(os.path.join(self.live_bench, "sites", "common_site_config.json"), "w") as fh:
            json.dump(cfg, fh)
        proc, log = self._run_configure()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("restart vybench.worker", log)
        self.assertEqual(self._bench_cfg()["redis_cache"], "rediss://:pw@cache.internal:6380/0")
        self.assertEqual(self._bench_cfg()["root_password"], "ext-pw")

        # Switch back to bundled: preserved datadir password & socket are restored.
        self._set_cfg(**{"mariadb.provider": "bundled", "redis.provider": "bundled"})
        proc, log = self._run_configure()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("start --enable vybench.mariadb", log)
        self.assertIn("start --enable vybench.redis", log)
        cfg2 = self._bench_cfg()
        self.assertEqual(cfg2["db_host"], "127.0.0.1")
        self.assertEqual(cfg2["db_port"], 3306)
        self.assertEqual(cfg2["db_socket"], os.path.join(self.common, "run", "mysql.sock"))
        self.assertEqual(cfg2["root_password"], "bundled-secret")
        self.assertEqual(cfg2["redis_cache"], "redis://127.0.0.1:6379")

    def test_validation_rejects_bad_datastore_settings_before_mutating(self):
        cases = [
            {"mariadb.provider": "sqlite"},
            {"redis.provider": "memcached"},
            {"mariadb.provider": "external", "mariadb.host": "bad host;rm"},
            {"mariadb.provider": "external", "mariadb.port": "99999"},
            {"mariadb.provider": "external", "mariadb.port": "0"},
            {"redis.provider": "external", "redis.url": "http://bad:6379"},
            {"mariadb.purge": "yes"},
        ]
        for bad in cases:
            with self.subTest(bad=bad):
                for p in os.listdir(self.cfg_dir):
                    os.unlink(os.path.join(self.cfg_dir, p))
                self._set_cfg(**bad)
                proc, log = self._run_configure()
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(log, [])
                self.assertFalse(os.path.exists(os.path.join(self.common, "datastores.env")))

    def test_purge_guards_and_execution(self):
        mdb_dir = os.path.join(self.common, "mariadb")
        redis_dir = os.path.join(self.common, "redis")
        os.makedirs(os.path.join(mdb_dir, "mysql"))
        os.makedirs(os.path.join(mdb_dir, "_site1db"))
        open(os.path.join(mdb_dir, "root_password"), "w").close()
        open(os.path.join(self.common, "run", "mysql.sock"), "w").close()
        open(os.path.join(redis_dir, "dump.rdb"), "w").close()

        # Refuses while bundled.
        self._set_cfg(**{"mariadb.provider": "bundled", "mariadb.purge": "true"})
        proc, _ = self._run_configure()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("mariadb.provider=none", proc.stderr)
        self.assertTrue(os.path.isdir(os.path.join(mdb_dir, "_site1db")))

        # Refuses while service is still active.
        self._set_svc("mariadb", "active")
        self._set_cfg(**{"mariadb.provider": "none", "mariadb.purge": "true"})
        proc, _ = self._run_configure()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("still running", proc.stderr)

        # Stopped, but refuses plain purge=true when site DBs exist.
        self._set_svc("mariadb", "inactive")
        proc, _ = self._run_configure()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("_site1db", proc.stderr)
        self.assertIn("mariadb.purge=force", proc.stderr)
        self.assertTrue(os.path.isdir(os.path.join(mdb_dir, "_site1db")))

        # purge=force deletes everything and unsets mariadb.purge.
        self._set_cfg(**{"mariadb.purge": "force"})
        proc, _ = self._run_configure()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(os.listdir(mdb_dir), [])
        self.assertFalse(os.path.exists(os.path.join(self.common, "run", "mysql.sock")))
        self.assertIsNone(self._get_cfg("mariadb.purge"))

        # Plain purge=true succeeds when only system dirs exist.
        os.makedirs(os.path.join(mdb_dir, "mysql"))
        os.makedirs(os.path.join(mdb_dir, "performance_schema"))
        self._set_cfg(**{"mariadb.purge": "true"})
        proc, _ = self._run_configure()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(os.listdir(mdb_dir), [])

        # Redis purge: refuses while active, succeeds once stopped.
        self._set_svc("redis", "active")
        self._set_cfg(**{"redis.provider": "none", "redis.purge": "true"})
        self.assertNotEqual(self._run_configure()[0].returncode, 0)
        self._set_svc("redis", "inactive")
        proc, _ = self._run_configure()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(os.listdir(redis_dir), [])
        self.assertIsNone(self._get_cfg("redis.purge"))

    def test_datastore_wrappers_refuse_start_when_not_bundled(self):
        with open(os.path.join(self.common, "datastores.env"), "w") as fh:
            fh.write("VYBENCH_MARIADB=external\nVYBENCH_REDIS=none\n")
        env = {
            "PATH": self.stubs + ":" + os.environ.get("PATH", "/usr/bin:/bin"),
            "SNAP": self.snap, "SNAP_COMMON": self.common, "SNAP_INSTANCE_NAME": "vybench",
        }
        p_mdb = subprocess.run([os.path.join(self.snap, "bin", "mariadb-wrapper")],
                               env=env, capture_output=True, text=True)
        self.assertNotEqual(p_mdb.returncode, 0)
        self.assertIn("mariadb.provider is 'external'", p_mdb.stderr)
        self.assertEqual(os.listdir(os.path.join(self.common, "mariadb")), [])

        p_red = subprocess.run([os.path.join(self.snap, "bin", "redis-wrapper")],
                               env=env, capture_output=True, text=True)
        self.assertNotEqual(p_red.returncode, 0)
        self.assertIn("redis.provider is 'none'", p_red.stderr)

    def test_bench_wrapper_guards_remote_db_host_and_warns_on_none(self):
        # Replace python3.14 in live_bench with a stub that prints MYSQL_UNIX_PORT.
        for d in ("apps", "logs", "config/pids", "sites", "env/bin"):
            os.makedirs(os.path.join(self.live_bench, d), exist_ok=True)
        py = os.path.join(self.live_bench, "env", "bin", "python3.14")
        with open(py, "w") as fh:
            fh.write("#!/bin/sh\nprintenv MYSQL_UNIX_PORT || echo UNSET\n")
        os.chmod(py, 0o755)
        with open(os.path.join(self.live_bench, "env", "bin", "bench"), "w") as fh:
            fh.write("#!/bin/sh\nexit 0\n")
        os.chmod(os.path.join(self.live_bench, "env", "bin", "bench"), 0o755)
        with open(os.path.join(self.live_bench, "sites", "common_site_config.json"), "w") as fh:
            json.dump({"db_type": "mariadb"}, fh)

        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "SNAP": self.snap, "SNAP_COMMON": self.common, "SNAP_INSTANCE_NAME": "vybench",
        }
        bench_bin = os.path.join(self.snap, "bin", "bench-wrapper")

        # Bundled MariaDB: remote --db-host is blocked instead of silently going local.
        p = subprocess.run([bench_bin, "new-site", "a.localhost", "--db-host", "db.lan"],
                           env=env, capture_output=True, text=True)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("mariadb.provider=external mariadb.host=db.lan", p.stderr)

        # Bundled MariaDB + explicit --db-type postgres: allowed, socket unset.
        p = subprocess.run([bench_bin, "new-site", "pg.localhost", "--db-type", "postgres",
                            "--db-host", "pg.lan"], env=env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.strip(), "UNSET")

        # External MariaDB: remote --db-host allowed, MYSQL_UNIX_PORT unset.
        with open(os.path.join(self.common, "datastores.env"), "w") as fh:
            fh.write("VYBENCH_MARIADB=external\nVYBENCH_DB_HOST=db.lan\nVYBENCH_REDIS=bundled\n")
        p = subprocess.run([bench_bin, "new-site", "a.localhost", "--db-host", "db.lan"],
                           env=env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.strip(), "UNSET")

        # provider=none: warns clearly on site commands, stays quiet on version.
        with open(os.path.join(self.common, "datastores.env"), "w") as fh:
            fh.write("VYBENCH_MARIADB=none\nVYBENCH_REDIS=none\n")
        p = subprocess.run([bench_bin, "new-site", "a.localhost"],
                           env=env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0)
        self.assertIn("no MariaDB is configured", p.stderr)
        self.assertIn("no Redis is configured", p.stderr)

        p_ver = subprocess.run([bench_bin, "version"], env=env, capture_output=True, text=True)
        self.assertEqual(p_ver.returncode, 0)
        self.assertNotIn("no MariaDB is configured", p_ver.stderr)

    def test_configure_rejects_malicious_bind_and_nginx_port(self):
        for bad in (
            {"bind": "127.0.0.1;evil"},
            {"bind": "not-an-ip"},
            {"nginx-port": "80; include /etc/passwd"},
            {"nginx-port": "0"},
            {"nginx-port": "70000"},
        ):
            with self.subTest(bad=bad):
                for p in os.listdir(self.cfg_dir):
                    os.unlink(os.path.join(self.cfg_dir, p))
                self._set_cfg(**bad)
                proc, log = self._run_configure()
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(log, [])

    def test_app_wrappers_refuse_start_when_datastore_none_and_redis_binds_loopback(self):
        for name in ("web-wrapper", "worker-wrapper", "scheduler-wrapper",
                     "socketio-wrapper", "nginx-wrapper"):
            shutil.copy(os.path.join(ROOT, "snap", "local", "bin", name),
                        os.path.join(self.snap, "bin", name))
        with open(os.path.join(self.common, "datastores.env"), "w") as fh:
            fh.write("VYBENCH_MARIADB=none\nVYBENCH_REDIS=bundled\n")
        env = {
            "PATH": self.stubs + ":" + os.environ.get("PATH", "/usr/bin:/bin"),
            "SNAP": self.snap, "SNAP_COMMON": self.common, "SNAP_INSTANCE_NAME": "vybench",
        }
        for name in ("web-wrapper", "worker-wrapper", "scheduler-wrapper",
                     "socketio-wrapper", "nginx-wrapper"):
            with self.subTest(wrapper=name):
                p = subprocess.run([os.path.join(self.snap, "bin", name)],
                                   env=env, capture_output=True, text=True)
                self.assertNotEqual(p.returncode, 0)
                self.assertIn("MariaDB is disabled (provider=none)", p.stderr)

        # redis-wrapper must bind strictly to 127.0.0.1 with protected-mode yes.
        os.makedirs(os.path.join(self.snap, "usr", "bin"), exist_ok=True)
        redis_stub = os.path.join(self.snap, "usr", "bin", "redis-server")
        with open(redis_stub, "w") as fh:
            fh.write("#!/bin/sh\nprintf '%s\\n' \"$*\"\n")
        os.chmod(redis_stub, 0o755)
        p_red = subprocess.run([os.path.join(self.snap, "bin", "redis-wrapper")],
                               env=env, capture_output=True, text=True)
        self.assertEqual(p_red.returncode, 0, p_red.stderr)
        self.assertIn("--bind 127.0.0.1", p_red.stdout)
        self.assertIn("--protected-mode yes", p_red.stdout)

    def test_fpm_wrapper_rejects_untrusted_binary_and_bad_sha256(self):
        shutil.copy(os.path.join(ROOT, "snap", "local", "bin", "fpm-wrapper"),
                    os.path.join(self.snap, "bin", "fpm-wrapper"))
        os.makedirs(os.path.join(self.snap, "usr", "bin"), exist_ok=True)
        bundled = os.path.join(self.snap, "usr", "bin", "fpm")
        with open(bundled, "w") as fh:
            fh.write("#!/bin/sh\necho BUNDLED_FPM\n")
        os.chmod(bundled, 0o755)

        # Plant a non-root / group-writable trojan in $SNAP_COMMON/bin/fpm.
        os.makedirs(os.path.join(self.common, "bin"), exist_ok=True)
        trojan = os.path.join(self.common, "bin", "fpm")
        with open(trojan, "w") as fh:
            fh.write("#!/bin/sh\necho TROJAN_FPM\n")
        os.chmod(trojan, 0o775)
        env = {
            "PATH": self.stubs + ":" + os.environ.get("PATH", "/usr/bin:/bin"),
            "SNAP": self.snap, "SNAP_COMMON": self.common, "SNAP_INSTANCE_NAME": "vybench",
        }
        p = subprocess.run([os.path.join(self.snap, "bin", "fpm-wrapper"), "--version"],
                           env=env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.strip(), "BUNDLED_FPM")

        # Stub curl returning a binary whose SHA-256 does NOT match the .sha256 file.
        user_common = os.path.join(self.tmp, "user_common")
        os.makedirs(user_common)
        curl_stub = os.path.join(self.stubs, "curl")
        with open(curl_stub, "w") as fh:
            fh.write(textwrap.dedent('''\
                #!/bin/sh
                OUT="" URL=""
                while [ $# -gt 0 ]; do
                  case "$1" in
                    -o) OUT="$2"; shift ;;
                    https://*) URL="$1" ;;
                  esac
                  shift
                done
                case "$URL" in
                  */releases/latest) echo '{"tag_name": "v4.8.0"}' ;;
                  *.sha256) printf '%064d  fpm-linux-amd64\\n' 0 > "$OUT" ;;
                  *) echo "corrupted-payload" > "$OUT" ;;
                esac
            '''))
        os.chmod(curl_stub, 0o755)
        env_upd = dict(env, SNAP_USER_COMMON=user_common)
        p_upd = subprocess.run([os.path.join(self.snap, "bin", "fpm-wrapper"), "update"],
                               env=env_upd, capture_output=True, text=True)
        self.assertNotEqual(p_upd.returncode, 0)
        self.assertIn("SHA-256 mismatch", p_upd.stderr)
        self.assertFalse(os.path.exists(os.path.join(user_common, "bin", "fpm")))

    def test_configure_developer_mode_materialises_and_roundtrips_to_production(self):
        # Initial production configure creates symlinks into squashfs.
        proc, log = self._run_configure()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(os.path.islink(os.path.join(self.live_bench, "apps")))
        self.assertTrue(os.path.islink(os.path.join(self.live_bench, "env")))

        # Switch to developer mode: stops app tier, materialises apps/env/assets, sets developer_mode=1.
        self._set_cfg(mode="developer")
        proc, log = self._run_configure()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("stop --disable vybench.web", log)
        self.assertIn("stop --disable vybench.nginx", log)
        self.assertIn("stop --disable vybench.watch", log)
        for rel in ("apps", "env", os.path.join("sites", "assets")):
            p = os.path.join(self.live_bench, rel)
            self.assertTrue(os.path.isdir(p), rel)
            self.assertFalse(os.path.islink(p), rel)
        self.assertEqual(self._bench_cfg().get("developer_mode"), 1)

        # Round-trip back to production: preserves materialised trees, sets developer_mode=0.
        self._set_cfg(mode="production")
        proc, log = self._run_configure()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("start --enable vybench.web", log)
        self.assertFalse(os.path.islink(os.path.join(self.live_bench, "apps")))
        self.assertFalse(os.path.islink(os.path.join(self.live_bench, "env")))
        self.assertEqual(self._bench_cfg().get("developer_mode"), 0)

    def test_mariadb_checker_catches_env_prefixed_violation(self):
        bad = os.path.join(self.tmp, "bad-wrapper")
        with open(bad, "w") as fh:
            fh.write('#!/bin/sh\nMYSQL_PWD="$PW" mariadb-admin -u root shutdown\n')
        proc = subprocess.run([sys.executable, "-B", CHECKER, bad],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("mariadb-admin must have --no-defaults", proc.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
