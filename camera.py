"""The printer camera's model: where it sits, where it points, and its lens.

Coordinates are the printer's own, in mm: X and Y as in the G-code, and Z measured from
the plane of the nozzle's tip (up is positive). On a printer whose bed drops as the print
grows (the Bambu Lab P1 and X1 series), the toolhead moves only in X and Y, so that plane
is fixed in the camera's frame. A point the G-code laid at height z, seen while the
nozzle is at height z_nozzle, sits at Z = z - z_nozzle.

The lens is a fisheye (Kannala-Brandt, the model OpenCV's fisheye module uses): a ray at
angle theta from the optical axis lands at radius f * theta * (1 + k1 theta^2 + k2
theta^4 + k3 theta^6 + k4 theta^8) from the principal point. A polynomial like this can
stop growing and fold back past some angle, drawing points far outside the view inside
the frame; project() treats anything past that angle as out of view.
"""
import json
import math
from dataclasses import asdict, dataclass

import numpy as np


@dataclass
class Camera:
    x: float  # position, mm (Z from the nozzle's plane)
    y: float
    z: float
    yaw: float  # degrees: the optical axis turned from +Y toward +X
    pitch: float  # degrees below horizontal
    roll: float  # degrees about the optical axis
    f: float  # pixels per radian
    u0: float  # principal point, pixels
    v0: float
    k1: float = 0.0
    k2: float = 0.0
    k3: float = 0.0
    k4: float = 0.0
    width: int = 1280
    height: int = 720

    NAMES = ("x", "y", "z", "yaw", "pitch", "roll", "f", "u0", "v0", "k1", "k2", "k3",
             "k4")

    def vector(self):
        return np.array([getattr(self, n) for n in self.NAMES], dtype=float)

    @classmethod
    def from_vector(cls, v, width=1280, height=720):
        return cls(*map(float, v), width=width, height=height)

    def axes(self):
        """The camera's right, down, and forward unit vectors, in printer coordinates."""
        yaw, pitch, roll = map(math.radians, (self.yaw, self.pitch, self.roll))
        fwd = np.array([math.sin(yaw) * math.cos(pitch), math.cos(yaw) * math.cos(pitch),
                        -math.sin(pitch)])
        right = np.array([math.cos(yaw), -math.sin(yaw), 0.0])
        down = np.cross(fwd, right)
        c, s = math.cos(roll), math.sin(roll)
        return c * right + s * down, -s * right + c * down, fwd

    def radius(self, theta):
        """The lens: distance from the principal point, in pixels, of a ray theta
        radians off the optical axis."""
        t2 = np.asarray(theta, dtype=float) ** 2
        poly = 1 + t2 * (self.k1 + t2 * (self.k2 + t2 * (self.k3 + t2 * self.k4)))
        return self.f * np.asarray(theta) * poly

    def theta_max(self):
        """The angle off the axis past which the lens's radius stops growing, in radians
        (pi if it never does): beyond it the model folds back."""
        t = np.linspace(0.0, math.pi, 1801)
        grows = np.diff(self.radius(t)) > 0
        return float(t[np.argmin(grows)]) if not grows.all() else math.pi

    def project(self, pts):
        """Pixel coordinates (u, v) and depth along the optical axis for an (N, 3) array
        of points. Points behind the camera, or past the angle where the lens folds back,
        get depth <= 0."""
        pts = np.asarray(pts, dtype=float)
        right, down, fwd = self.axes()
        d = pts - np.array([self.x, self.y, self.z])
        xc, yc, zc = d @ right, d @ down, d @ fwd
        rho = np.hypot(xc, yc)
        theta = np.arctan2(rho, zc)
        r = self.radius(theta)
        scale = np.divide(r, rho, out=np.zeros_like(r), where=rho > 1e-12)
        zc = np.where(theta > self.theta_max(), -1.0, zc)
        return self.u0 + xc * scale, self.v0 + yc * scale, zc

    def rays(self, u, v):
        """Unit vectors, in printer coordinates, along the rays through pixels (u, v): the
        inverse of project()."""
        du = np.asarray(u, dtype=float) - self.u0
        dv = np.asarray(v, dtype=float) - self.v0
        r = np.hypot(du, dv)
        t = np.linspace(0.0, min(self.theta_max(), 0.99 * math.pi), 4001)
        theta = np.interp(r, self.radius(t), t)
        s = np.divide(np.sin(theta), r, out=np.zeros_like(r), where=r > 1e-9)
        right, down, fwd = self.axes()
        return ((du * s)[..., None] * right + (dv * s)[..., None] * down +
                np.cos(theta)[..., None] * fwd)

    def save(self, path, **extra):
        data = asdict(self)
        data.update(extra)
        with open(path, "w") as f:
            json.dump(data, f, indent=2)
            f.write("\n")

    @classmethod
    def load(cls, path):
        with open(path) as f:
            data = json.load(f)
        keys = set(cls.__dataclass_fields__)
        return cls(**dict((k, v) for k, v in data.items() if k in keys))
