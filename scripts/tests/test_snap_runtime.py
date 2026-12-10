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
            [sys.executable] + args + ["-c", code],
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
        proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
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
        proc = subprocess.run([sys.executable, "-c", code], env=_clean_env(),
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
    def test_pythonpath_puts_shim_first(self):
        yaml_line = re.search(r"^\s*PYTHONPATH:\s*(\S+)", _read(SNAPCRAFT), re.M).group(1)
        self.assertEqual(yaml_line.split(":")[0], "$SNAP/lib/python")
        sh_line = re.search(r'^export PYTHONPATH="([^"]+)"', _read(SNAP_COMMON), re.M).group(1)
        self.assertEqual(sh_line.split(":")[0], "$SNAP/lib/python")

    def test_pth_imports_shim(self):
        # Both writers must emit the exact same, revert-tolerant import line.
        self.assertIn(f"'{PTH_IMPORT}'", _read(SNAPCRAFT))
        self.assertIn(f"local pth_import='{PTH_IMPORT}'", _read(SNAP_COMMON))
        self.assertNotRegex(_read(SNAPCRAFT) + _read(SNAP_COMMON), r"\\nimport _vybench_snap_shim\\n")

    def test_snap_common_uses_helper_and_never_patches_frappe(self):
        text = _read(SNAP_COMMON)
        self.assertIn("lib/vybench/revert_frappe_low_prio_patch.py", text)
        self.assertNotRegex(text, r"\bwrap_try\b")
        self.assertNotIn("<<'PYEOF' 2>/dev/null || true\nimport re", text)

    def test_shim_files_present(self):
        for rel in ("lib/python/sitecustomize.py", "lib/python/_vybench_snap_shim.py",
                    "lib/vybench/revert_frappe_low_prio_patch.py"):
            self.assertTrue(os.path.isfile(os.path.join(ROOT, "snap", "local", rel)), rel)


if __name__ == "__main__":
    unittest.main(verbosity=2)
