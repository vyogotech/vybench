"""vybench snap: load the runtime confinement shims at interpreter startup.

The shim itself lives in _vybench_snap_shim.py (see its docstring for the why).
This file only exists so that every interpreter with $SNAP/lib/python on
PYTHONPATH picks the shim up; the venv's _vybench_snap.pth loads the same module
independently for interpreters that run without PYTHONPATH.

$SNAP/lib/python is placed FIRST on PYTHONPATH so no other sitecustomize module
(from site-packages, apps/frappe, or the stdlib) can shadow this one.

Interpreter startup must never fail because of vybench, so any error here is
swallowed; packaging tests (scripts/test-packaging-fast.sh, validate-snap.sh)
are what guarantee the shim is actually present and working.
"""

try:
    import _vybench_snap_shim  # noqa: F401
except Exception:
    pass
