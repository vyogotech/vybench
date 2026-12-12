"""Runtime compatibility shims for vybench under strict Snap confinement.

Under strict Snap confinement, syscalls such as ioprio_set(2) (and sometimes
setpriority(2)) are blocked by snapd's seccomp/AppArmor profile for unprivileged
daemons. Frappe's frappe.commands.popen() uses preexec_fn=set_low_prio, which
imports psutil and calls psutil.Process().nice(19) and ionice(...); any
uncaught exception in preexec_fn aborts subprocess.Popen before exec.

This module makes psutil's priority *setters* best-effort: a denied
nice()/ionice() change is swallowed instead of aborting the caller. Getters,
argument validation (ValueError/TypeError) and every other psutil API are left
untouched.

It is loaded two independent ways so that neither is a single point of failure:

  1. sitecustomize.py, which sits first on PYTHONPATH (snapcraft.yaml and
     snap-common.sh both set it), imports this module.
  2. _vybench_snap.pth in the venv's site-packages adds this directory to
     sys.path and imports this module via an ``import`` line. That covers
     interpreters started with PYTHONPATH cleared (``env -i``, ``python -I``,
     tools that sanitise the environment) and does not depend on no other
     ``sitecustomize`` module shadowing ours.

Keeping the fix here leaves apps/frappe completely unmodified, so
`git -C apps/frappe status` stays clean for `bench update` and audits. psutil
is patched lazily through an import hook, so it is never imported at Python
startup by this module.

Importing this module must never raise: it runs during interpreter startup for
every Python process in the snap.
"""

import sys

_PATCH_FLAG = "_vybench_low_prio_patched"


def _patch_psutil(mod):
    process_cls = getattr(mod, "Process", None)
    if process_cls is None:
        return
    # The flag lives on the class, not the module: importlib.reload(psutil)
    # re-executes the module in the same namespace and creates a fresh,
    # unpatched Process class, while a module-level flag would survive.
    if getattr(process_cls, _PATCH_FLAG, False):
        return

    access_denied = getattr(mod, "AccessDenied", None)
    catch_types = (OSError,) if access_denied is None else (access_denied, OSError)

    orig_nice = getattr(process_cls, "nice", None)
    if callable(orig_nice):
        def _safe_nice(self, value=None):
            if value is None:
                return orig_nice(self)
            try:
                return orig_nice(self, value)
            except catch_types:
                return None

        _safe_nice.__doc__ = getattr(orig_nice, "__doc__", None)
        _safe_nice.__wrapped__ = orig_nice
        process_cls.nice = _safe_nice

    orig_ionice = getattr(process_cls, "ionice", None)
    if callable(orig_ionice):
        def _safe_ionice(self, ioclass=None, value=None):
            if ioclass is None and value is None:
                return orig_ionice(self)
            try:
                if value is None:
                    return orig_ionice(self, ioclass)
                return orig_ionice(self, ioclass, value)
            except catch_types:
                return None

        _safe_ionice.__doc__ = getattr(orig_ionice, "__doc__", None)
        _safe_ionice.__wrapped__ = orig_ionice
        process_cls.ionice = _safe_ionice

    setattr(process_cls, _PATCH_FLAG, True)


class _PatchedLoader:
    """Delegating loader that patches psutil right after it executes."""

    def __init__(self, loader):
        self._loader = loader

    def create_module(self, spec):
        if hasattr(self._loader, "create_module"):
            return self._loader.create_module(spec)
        return None

    def exec_module(self, module):
        self._loader.exec_module(module)
        try:
            _patch_psutil(module)
        except Exception:
            # Never turn a working `import psutil` into a failing one.
            pass

    def __getattr__(self, name):
        return getattr(self._loader, name)


class _VybenchPsutilFinder:
    """Meta-path finder that wraps psutil's real loader with _PatchedLoader."""

    def __init__(self):
        self._active = False

    def find_spec(self, fullname, path, target=None):
        if fullname != "psutil" or self._active:
            return None
        self._active = True
        try:
            for finder in list(sys.meta_path):
                if type(finder).__name__ == "_VybenchPsutilFinder":
                    continue
                find_spec = getattr(finder, "find_spec", None)
                if find_spec is None:
                    continue
                spec = find_spec(fullname, path, target)
                if spec is not None:
                    if spec.loader is not None and hasattr(spec.loader, "exec_module"):
                        spec.loader = _PatchedLoader(spec.loader)
                    return spec
            return None
        finally:
            self._active = False


def install():
    """Install the psutil hook (idempotent). Returns True if the hook is active."""
    if "psutil" in sys.modules:
        try:
            _patch_psutil(sys.modules["psutil"])
        except Exception:
            pass
    # Compare by class name, not identity: if this file is ever imported under
    # two module names, the second copy must still see the first copy's hook.
    if not any(type(f).__name__ == "_VybenchPsutilFinder" for f in sys.meta_path):
        sys.meta_path.insert(0, _VybenchPsutilFinder())
    return True


try:
    install()
except Exception:
    pass
