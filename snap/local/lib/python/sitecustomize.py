"""vybench snap: load the runtime confinement shims at interpreter startup.

The shim itself lives in _vybench_snap_shim.py (see its docstring for the why).
This file only exists so that every interpreter with $SNAP/lib/python on
PYTHONPATH picks the shim up; the venv's _vybench_snap.pth loads the same module
independently for interpreters that run without PYTHONPATH.

$SNAP/lib/python is placed FIRST on PYTHONPATH so no other sitecustomize module
(from site-packages, apps/frappe, or the stdlib) can shadow this one. To stay
backward compatible with benches that rely on a sitecustomize of their own
(e.g. one a developer dropped into the venv), this file then chain-loads the
next sitecustomize on sys.path, exactly as Python would have without us.

Interpreter startup must never fail because of vybench, so errors in our own
part are swallowed; packaging tests (scripts/test-packaging-fast.sh,
validate-snap.sh) are what guarantee the shim is actually present and working.
Errors raised by a chained, user-supplied sitecustomize propagate unchanged, so
Python reports them exactly as it did before vybench was on PYTHONPATH.
"""

try:
    import _vybench_snap_shim  # noqa: F401
except Exception:
    pass


def _find_next_sitecustomize():
    """Return the spec of the sitecustomize we shadow, or None."""
    try:
        import importlib.machinery
        import os
        import sys

        here = os.path.dirname(os.path.realpath(__file__))
        rest = [p for p in sys.path
                if os.path.realpath(p or os.curdir) != here]
        spec = importlib.machinery.PathFinder.find_spec("sitecustomize", rest)
        if spec is None or spec.loader is None:
            return None
        if spec.origin and os.path.realpath(spec.origin) == os.path.realpath(__file__):
            return None
        return spec
    except Exception:
        return None


_next = _find_next_sitecustomize()
if _next is not None:
    import importlib.util as _ilu

    _chained = _ilu.module_from_spec(_next)
    _next.loader.exec_module(_chained)  # user code: let its errors surface
    del _ilu, _chained
del _next, _find_next_sitecustomize
