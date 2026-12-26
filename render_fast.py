"""The renderer in C (render_fast.c): render_layer's geometry, many times faster. The live
page's views need it (composite.py); the checks still use render_layer's own.

    import render_fast; render_fast.use(threads=4)   # in place of render_layer's

It is built with gcc the first time it is imported, and again when render_fast.c changes.
Without gcc, or if the build fails, ERROR says why and picture() can't be used.

It is built for this computer's own CPU. RENDER_FAST_MARCH, in the environment, names
another for gcc's -march; empty, it builds for any CPU of the kind (the Dockerfile does).
"""
import ctypes as C
import os
import subprocess
import threading
from pathlib import Path

import numpy as np

import render_layer

HERE = Path(__file__).resolve().parent
F = np.ctypeslib.ndpointer(np.float32, flags="C")
PLAIN = render_layer.surface_points, render_layer.render
THREADS = 1


class View(C.Structure):
    _fields_ = [("pos", C.c_double * 3), ("right", C.c_double * 3), ("down", C.c_double * 3),
                ("fwd", C.c_double * 3), ("u0", C.c_double), ("v0", C.c_double),
                ("lens", C.c_void_p), ("entries", C.c_int64), ("top", C.c_double),
                ("w", C.c_int64), ("h", C.c_int64)]


def library():
    src, out = HERE / "render_fast.c", HERE / "build" / "render_fast.so"
    if not out.exists() or out.stat().st_mtime < src.stat().st_mtime:
        out.parent.mkdir(exist_ok=True)
        march = os.environ.get("RENDER_FAST_MARCH", "native")
        subprocess.run(["gcc", "-O3", *([f"-march={march}"] if march else []), "-ffast-math",
                        "-fno-finite-math-only", "-fopenmp", "-shared", "-fPIC", str(src),
                        "-o", f"{out}.new", "-lm"],
                       check=True, capture_output=True)
        os.replace(f"{out}.new", out)  # a running program keeps the old one
    lib = C.CDLL(str(out))
    lib.render.argtypes = [C.POINTER(View), C.c_int64, C.c_int64, *[F] * 7, C.c_double,
                           C.c_double, C.c_int, C.c_int, F, F, F]
    lib.render.restype = None
    return lib


try:
    LIB, ERROR = library(), None
except (OSError, subprocess.CalledProcessError) as e:
    detail = getattr(e, "stderr", b"") or b""
    LIB, ERROR = None, f"can't build render_fast.c: {e} {detail.decode(errors='replace')[-300:]}"
VIEWS, LOCK = {}, threading.Lock()  # the lock: two threads may draw at once


def view(cam):
    key = tuple(cam.vector()), cam.width, cam.height
    with LOCK:
        return VIEWS[key][0] if key in VIEWS else make_view(cam, key)


def make_view(cam, key):
    top = np.tan(min(cam.theta_max(), np.radians(80))) ** 2
    t = np.sqrt(np.linspace(0, top, 1 << 14))
    lens = np.divide(cam.radius(np.arctan(t)), t, out=np.full_like(t, cam.f), where=t > 0)
    lens = np.r_[lens, lens[-1]].astype(np.float32)
    right, down, fwd = cam.axes()
    vec = lambda a: (C.c_double * 3)(*a)
    v = View(vec((cam.x, cam.y, cam.z)), vec(right), vec(down), vec(fwd), cam.u0, cam.v0,
             lens.ctypes.data, len(lens) - 1, top, cam.width, cam.height)
    VIEWS[key] = v, lens  # the lens table must outlive the view that points to it
    return v


def picture(cam, tp, layer, step=render_layer.STEP, first=0, threads=None, rows=1, now=None):
    """(depth, height, shade) of the lines from layer first to layer, each the frame's
    size, with the nozzle where it is once layer now (default: layer) is done
    (Toolpath.nozzle_z)."""
    if LIB is None:
        raise RuntimeError(ERROR)
    out = [np.empty((cam.height, cam.width), np.float32) for _ in range(3)]
    a, b = np.searchsorted(tp.layer, (first, layer + 1))
    col = [np.ascontiguousarray(getattr(tp, n), np.float32)
           for n in ("x0", "y0", "x1", "y1", "z", "width", "height")]
    LIB.render(C.byref(view(cam)), a, b, *col, float(tp.nozzle_z(now or layer)), step, rows,
               threads or THREADS, *out)
    return out


class Lines:
    """Stands in for render_layer's points: what render needs to draw them."""

    def __init__(self, *args):
        self.args = args


def surface_points(tp, layer, step=render_layer.STEP, first=0):
    return Lines(tp, layer, step, first), None, None


def render(cam, pts, normals, color):
    depth, height, shade = picture(cam, *pts.args)
    return shade[..., None] * np.asarray(color, np.float64), np.isfinite(depth), height


def use(threads=1):
    """Draw with this renderer wherever render_layer is used, in this process."""
    global THREADS
    if LIB is None:
        raise RuntimeError(ERROR)
    THREADS = threads
    render_layer.surface_points, render_layer.render = surface_points, render
