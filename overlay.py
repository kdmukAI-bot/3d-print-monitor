#!/usr/bin/env python3
"""Draw what the checks make of a still.

    overlay.py JOB.gcode.3mf RECORDING --camera camera.json --at HHMMSS -o view.jpg
    overlay.py JOB.gcode.3mf RECORDING --camera camera.json --at HHMMSS --alert -o alert.jpg

The first is a full-screen view: each part outlined in green with its name from the
G-code, the layer's lines in color by what they are (--progress: those already printed in
the filament's color), and the printhead in yellow, with the camera's own picture and the print as the
G-code has it as small windows in the top corners. The second is the picture for an alert,
three panels of the same area: before the problem, after it, and marked. The first two are
as the camera saw them.

The parts keep their own color and the rest of the picture is darkened, or lightened for a
dark filament, so the marks are readable whatever the print's color. Red is for problems
only: whatever is out of place, and a ghost of a part that failed or was skipped.
RECORDING is as in replay.py, which runs first, from --warm minutes before --at.
"""
import dataclasses
import io
import sys
import time

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from scipy import ndimage as ndi

import empty_plate
import moves
import progress
import render_layer
import replay
import toolhead
import toolpath
from camera import Camera
from job import SUPPORTS, Job, enlarge

S = 2  # the drawing is done at this many times the still's size
GREEN, RED, YELLOW = (0, 255, 70), (255, 20, 20), (255, 235, 0)
GHOST = (255, 70, 60)
OTHER = (190, 120, 255)  # the lines of other features
LINES = {"Outer wall": (255, 0, 200), "Inner wall": (255, 140, 0), "Sparse infill": (0, 170, 255)}
GLOW = (95, 200, 255)  # a part seen through its supports
VEILS = dict(dark=((0, 0, 0), 0.68), light=((255, 255, 255), 0.62))
SCENE = 60.0  # the plate's and the chamber's usual brightness
LUMA = np.array([0.299, 0.587, 0.114])
WIDE = 1920  # the view's width
WINDOW = 600  # the small windows' width in it: they end above the parts' names


def slab(x0, back, z):
    """A level slice of the toolhead, from its beveled front corner to Y back."""
    return [(x0, -19, z), (x0 + 11, -28, z), (29, -28, z), (29, back, z), (x0, back, z)]


# The toolhead as it looks, where toolhead.BODY is made to cover it with room to spare.
HEAD = (np.array(slab(-23, 13, 11) + slab(-23, 13, 28) + slab(-17, 13, 4)),
        np.array(toolhead.ring(8, 4.5) + toolhead.ring(2, 0)),
        np.array([p for z in range(21, 112, 15) for p in slab(-25, 40, z)]))


def font(size, bold=True):
    for name in (f"DejaVuSans{'-Bold' if bold else ''}.ttf", "Arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    return ImageFont.load_default(size)


def write(d, at, text, size, fill="white", **k):
    d.text(at, text, font=font(size), fill=fill, stroke_width=max(2, size // 10),
           stroke_fill="black", **k)


def veil_for(color):
    """The veil that a filament's color stands out from more."""
    y = LUMA @ np.array(color, float)
    return max(VEILS.values(), key=lambda v: abs(y - SCENE * (1 - v[1]) - LUMA @ v[0] * v[1]))


def big(mask):
    """A mask of the still's pixels, at S times its size."""
    return np.repeat(np.repeat(mask, S, 0), S, 1)


class Overlay:
    def __init__(self, job, progress=False):
        """progress: draw the current layer's lines in their filament's color once they
        are printed. That suits several pictures of each layer. With one, the whole layer
        in color reads better."""
        self.job, self.cam, self.progress = job, enlarge(job.cam, S), progress
        self.size = self.cam.width, self.cam.height
        self.color = render_layer.filament_color(job.tp)
        self.colors = render_layer.filament_colors(job.tp)
        self._inside = None, None

    def head(self, line, t):
        """Pixels the toolhead covers at a moment of a progress.Timeline, blur
        included."""
        n = round(0.15 / moves.DT / 2)
        i = round(t / moves.DT)
        places = line.xy[np.clip(np.arange(i - n, i + n + 1), 0, len(line.xy) - 1)].round(1)
        return toolhead.silhouette(self.cam, HEAD, np.unique(places, axis=0), self.size)

    def draw(self, look, moment=None, all_lit=True, box=None, xray=False):
        """A still with everything marked, at S times its size. moment:
        progress.Progress's (time, timeline), for the lines and the printhead; all_lit:
        leave every part lit, not only what is out of place; box: the part of the still to
        return (default: all); xray: darken the supports too, and draw the parts where
        supports hide them."""
        scene = self.job.scene(look.layer, S, bare=xray)
        head = big(look.hidden) if moment is None else self.head(moment[1], moment[0])
        lit = np.zeros(head.shape, bool)
        for name, (cov, _) in scene.items():
            if all_lit and name not in look.gone:
                lit |= cov
        # The camera is above the nozzle, so where the two overlap, the toolhead is in
        # front.
        behind = np.zeros(head.shape, bool)
        if xray and all_lit:
            glow, _, _, front = self.inside(look.layer)
            behind = lit & front & ~head & ~big(look.marks)
        lit = lit & ~head & ~behind | big(look.marks)
        a = np.asarray(look.image.resize(self.size, Image.LANCZOS)).astype(np.float32)
        k = ndi.gaussian_filter(lit.astype(np.float32), 1.5)[..., None]
        color, share = veil_for(self.color)
        a = a * k + (a * (1 - share) + np.array(color, np.float32) * share) * (1 - k)
        if behind.any():
            k = 0.8 * ndi.gaussian_filter(behind.astype(np.float32), 1.0)[..., None]
            a = a * (1 - k) + glow * k
        for name in look.gone:
            if name in scene:
                self.ghost(a, name, look)
        a[self.outlines(scene, look.gone)] = GREEN
        im = Image.fromarray(a.clip(0, 255).astype(np.uint8))
        if moment is not None:
            self.lines(ImageDraw.Draw(im), moment, look.skipped, bare=xray)
            a = np.asarray(im).copy()
            a[ndi.binary_dilation(head, iterations=5) & ~head] = YELLOW
            im = Image.fromarray(a)
        im = self.mark(im, look.marks)
        d = ImageDraw.Draw(im)
        if moment is not None:
            u, v = self.project(moment[1].at(moment[0])[0][None])[0]
            d.ellipse((u - 12, v - 12, u + 12, v + 12), outline=YELLOW, width=5)
        box = tuple(S * v for v in box or (0, 0, *look.image.size))
        self.name_parts(d, scene, look, box)
        return im.crop(box)

    def project(self, xy):
        """Where points in the nozzle's plane are in the drawing."""
        u, v, _ = self.cam.project(np.c_[xy, np.zeros(len(xy))])
        return np.c_[u, v]

    def outlines(self, scene, gone):
        """The edges around the parts, without those behind nearer parts."""
        edge = np.zeros((self.cam.height, self.cam.width), bool)
        for name in sorted(scene, key=self.job.distance, reverse=True):
            if name not in gone and name in self.job.checked:
                cov = scene[name][0]
                edge = edge & ~cov | ndi.binary_dilation(cov, iterations=3) & ~cov
        return edge

    def solid(self, names, layer, color, shell=None):
        """A shaded picture of some parts."""
        return self.shade(names, layer, color, shell or self.job.shell)[0]

    def shade(self, names, layer, color, shell):
        """(a shaded picture of some parts, the pixels they cover, how high above the
        plate's side of the nozzle's plane each pixel is). It is drawn at the still's size:
        any larger, and the far walls would show through the gaps between the layers."""
        ids = [i for i, n in self.job.names.items() if n in names]
        some = shell.select(np.isin(shell.obj, ids) & (shell.layer <= layer))
        pts, normals, _ = render_layer.surface_points(some, layer, first=1)
        rgb, cov, z = render_layer.render(self.job.cam, pts, normals, np.array(color, float))
        near = ndi.distance_transform_edt(~cov, return_distances=False, return_indices=True)
        return big(ndi.gaussian_filter(rgb[tuple(near)], (0.8, 0.8, 0))), cov, z

    def inside(self, layer):
        """What an X-ray view needs: (the parts without their supports, in the glow's
        color; the supports; the pixels those cover; the pixels where one is in front of a
        part). The last layer's is kept."""
        if self._inside[0] != layer:
            names = list(self.job.parts)
            glow, cov, z = self.shade(names, layer, GLOW, self.job.bare)
            held = big(np.zeros((*cov.shape, 3))), np.zeros(cov.shape, bool), z
            if (self.job.supports.layer <= layer).any():
                held = self.shade(names, layer, (235, 235, 235), self.job.supports)
            # The camera looks down on everything printed, so of two things in one pixel,
            # the nearer is the higher one. A support only just higher touches the part.
            front = held[1] & (np.nan_to_num(held[2], nan=-1e9) > np.nan_to_num(z, nan=-1e9) + 0.4)
            front, all_held = (ndi.binary_closing(np.pad(m, 4), iterations=2)[4:-4, 4:-4]
                               for m in (front, held[1]))
            self._inside = layer, (glow, held[0], big(all_held), big(front))
        return self._inside[1]

    def ghost(self, a, name, look):
        """Draw a missing part see-through, behind the parts nearer to the camera."""
        scene = self.job.scene(look.layer, S)
        seen = scene[name][0].copy()
        rim = seen & ~ndi.binary_erosion(seen, iterations=3)
        for other, (cov, _) in scene.items():
            if other not in look.gone and self.job.distance(other) < self.job.distance(name):
                seen &= ~cov
        a[seen] = a[seen] * 0.5 + self.solid([name], look.layer, GHOST)[seen] * 0.57
        a[rim & seen] = GHOST

    def marked(self, marks):
        """What is out of place, at the drawing's size, and it with the white ring that
        mark draws around it."""
        k = ndi.zoom(marks.astype(np.float32), S, order=1)
        k = ndi.gaussian_filter(k, 0.5 * S) > 0.43
        return k, ndi.binary_dilation(k, iterations=S)

    def mark(self, im, marks):
        """Outline what is out of place in white and then red, leaving its own color."""
        if not marks.any():
            return im
        k, white = self.marked(marks)
        a = np.asarray(im).copy()
        a[ndi.binary_dilation(white, iterations=2 * S) & ~white] = RED
        a[white & ~k] = 255
        return Image.fromarray(a)

    def lines(self, d, moment, skipped, width=3, bare=False):
        """Draw the layer's lines, all in their own colors unless self.progress. bare:
        without the supports'."""
        t, line = moment
        layer = line.at(t)[1]
        m, reached = line.points[layer]
        uv = self.project(m[:, :2])
        names = self.job.path.features
        leave = [i for i, n in enumerate(names) if bare and n in SUPPORTS]
        todo = []
        for i in range(1, len(m)):
            if (m[i, 5] < 0 or int(m[i, 5]) in leave
                    or self.job.names.get(int(m[i, 6])) in skipped):
                continue
            took = max(reached[i] - reached[i - 1], 1e-6)
            f = float(np.clip((t - reached[i - 1]) / took, 0, 1)) if self.progress else 0.0
            cut = uv[i - 1] + f * (uv[i] - uv[i - 1])
            if f > 0:
                tool = int(m[i, 7])
                done = self.colors[tool] if tool < len(self.colors) else self.color
                d.line((*uv[i - 1], *cut), fill=done, width=width)
            if f < 1:
                todo.append(((*cut, *uv[i]), LINES.get(names[int(m[i, 5])], OTHER)))
        for at, color in todo:
            d.line(at, fill=color, width=width)

    def name_parts(self, d, scene, look, box, size=44):
        """Write each part's name above it, below it, or beside it, where it covers least.
        A name that doesn't fit in the box is left out."""
        taken, f, tall = [], font(size), 1.27 * size
        bodies = dict((n, c) for n, (c, _) in scene.items() if n in self.job.checked)
        for n in sorted(bodies, key=self.job.distance):
            ys, xs = np.nonzero(bodies[n])
            if not len(xs):
                continue
            bad = n in look.gone
            text = f"{n} (skipped)" if n in look.skipped else f"{n} (failed)" if bad else n
            w, middle = d.textlength(text, font=f), (xs.min() + xs.max()) / 2
            side, level = (xs.max() - xs.min()) / 2 + 8, (ys.min() + ys.max() - tall) / 2
            best = None
            for x, y in ((middle - w / 2, ys.min() - tall - 8), (middle - w / 2, ys.max() + 10),
                         (middle - side - w, level), (middle + side, level)):
                b = x - 6, y, x + w + 6, y + tall
                if b[0] < box[0] or b[1] < box[1] or b[2] > box[2] or b[3] > box[3]:
                    continue
                i = [int(v) for v in b]
                cost = sum(int(c[i[1]:i[3], i[0]:i[2]].sum()) for c in bodies.values())
                cost += sum(10 ** 6 for t in taken
                            if b[0] < t[2] and t[0] < b[2] and b[1] < t[3] and t[1] < b[3])
                if best is None or cost < best[0]:
                    best = cost, b
            if best:
                taken.append(best[1])
                write(d, (best[1][0] + 6, best[1][1]), text, size, GHOST if bad else "white")

    def expected(self, layer, moment=None, skipped=(), xray=False):
        """The plate and the parts that should be on it, drawn from the G-code. xray: with
        see-through supports."""
        h = self.job.height(layer)
        v, u = np.mgrid[0:self.job.cam.height, 0:self.job.cam.width]
        rays = self.job.cam.rays(u + 0.5, v + 0.5)
        far = (-h - self.cam.z) / np.minimum(rays[..., 2], -1e-6)
        xy = np.array([self.cam.x, self.cam.y]) + far[..., None] * rays[..., :2]
        on = (rays[..., 2] < -1e-4) & (xy > 0).all(-1) & (xy < 256).all(-1)
        a = np.zeros((*on.shape, 3), np.float32) + (17, 19, 24)
        a[on] = (46, 49, 56)
        a[on & (np.abs(xy / 32 - np.round(xy / 32)) * 32 < 0.35).any(-1)] = (66, 70, 80)
        a = big(a)
        names = [n for n in self.job.parts if n not in skipped]
        rgb = self.solid(names, layer, (235, 235, 235), self.job.bare if xray else None)
        for n, (cov, _) in self.job.scene(layer, S, bare=xray).items():
            if n in names:
                a[cov] = rgb[cov]
        if xray:
            _, held, cov, front = self.inside(layer)
            k = 0.22 * ndi.gaussian_filter((cov & front).astype(np.float32), 1.0)[..., None]
            a = a * (1 - k) + held * k
        im = Image.fromarray(a.clip(0, 255).astype(np.uint8))
        if moment is not None:
            d = ImageDraw.Draw(im)
            self.lines(d, moment, skipped, 4, xray)
            u, v = self.project(moment[1].at(moment[0])[0][None])[0]
            d.polygon(((u, v), (u - 16, v - 40), (u + 16, v - 40)), fill=YELLOW)
        return im

    def view(self, look, moment=None, all_lit=True, xray=False):
        """The full-screen view, with the camera's picture and the expected one as
        windows."""
        high = round(WIDE * self.size[1] / self.size[0])
        page = self.draw(look, moment, all_lit, xray=xray).resize((WIDE, high), Image.LANCZOS)
        small = WINDOW, round(WINDOW * high / WIDE)
        d = ImageDraw.Draw(page)
        for im, x, text in ((look.image, 0, "Camera"),
                            (self.expected(look.layer, moment, look.skipped, xray), WIDE - WINDOW,
                             "Expected, from the G-code")):
            page.paste(im.resize(small, Image.LANCZOS), (x, 0))
            d.rectangle((x, 0, x + small[0] - 1, small[1] - 1), outline=(90, 96, 110), width=2)
            write(d, (x + 12, 8), text, 24)
        y, down = 36, sorted(look.gone - look.skipped)
        standing = len(self.job.checked) - len(look.gone)
        clock = time.strftime("%H:%M:%S", time.localtime(look.time))
        lines = [(f"Part failed: {', '.join(down)}", 56, RED) if down else
                 (f"{standing} part{'s' * (standing != 1)} in place", 56, "white")]
        if look.marks.any() and not down:
            lines.append(("Something out of place", 48, RED))
        for text, size, color in (*lines, (f"Layer {look.layer + 1},  {clock}", 32, "white")):
            write(d, (WIDE / 2, y), text, size, color, anchor="ma")
            y += round(1.35 * size) + 6
        return page


class History:
    """The last looks, kept small, to pick an alert's pictures from."""

    LONG = 400  # looks kept
    OPEN = 0.02  # share of the problem that the toolhead may cover in a picture
    EARLIER = 6  # looks to go back at least: a problem is only found after a few
    PATIENCE = 20  # looks to wait for an open view of the problem

    def __init__(self, job):
        self.job, self.looks, self.dropped = job, [], 0

    def add(self, look):
        """Keep a look: its number, for alert()."""
        jpeg = io.BytesIO()
        look.image.save(jpeg, "JPEG", quality=92)
        small = dataclasses.replace(look, image=jpeg.getvalue(), hidden=np.packbits(look.hidden),
                                    marks=np.packbits(look.marks))
        self.looks.append(small)
        if len(self.looks) > self.LONG:
            self.looks.pop(0)
            self.dropped += 1
        return self.dropped + len(self.looks) - 1

    def bits(self, packed):
        h, w = self.job.cam.height, self.job.cam.width
        return np.unpackbits(packed, count=h * w).reshape(h, w).astype(bool)

    def full(self, look):
        return dataclasses.replace(
            look, image=Image.open(io.BytesIO(look.image)).convert("RGB"),
            hidden=self.bits(look.hidden), marks=self.bits(look.marks))

    def problem(self, look, failed):
        """What is out of place and where the parts that failed belong, and a bit
        around."""
        k = self.bits(look.marks)
        for name, (cov, _) in self.job.scene(look.layer).items():
            if name in failed:
                k |= cov
        return ndi.binary_dilation(k, iterations=8)

    def covered(self, look, area):
        """The share of an area that the toolhead may hide in a look."""
        return self.bits(look.hidden)[area].mean() if area.any() else 1.0

    def after(self, number):
        """The first open view of a problem since the look that found it, or None while
        there may still come one."""
        i = max(0, number - self.dropped)
        area = self.problem(self.looks[i], self.looks[i].failed)
        later = [(self.covered(x, area), x) for x in self.looks[i:i + self.PATIENCE]]
        good = next((x for c, x in later if c < self.OPEN), None)
        return good or (min(later, key=lambda x: x[0])[1] if len(later) == self.PATIENCE else None)

    def before(self, number, area):
        """The last open view of an area before a problem was there, or None."""
        i = max(0, number - self.dropped)
        failed = self.looks[i].failed
        free = [not (self.bits(x.marks) & area).any() for x in self.looks[:i + 1]]
        clean = max((j for j, f in enumerate(free) if f), default=0)
        for j in range(clean - self.EARLIER, -1, -1):
            x = self.looks[j]
            if (free[j] and self.covered(x, area) < self.OPEN
                    and all((x.scores.get(n) or 0) >= 0.8 for n in failed)):
                return x
        return None


def box_around(area, wide=2.0, pad=50, least=320):
    """A box around an area, wide times as wide as it is high."""
    h, w = area.shape
    ys, xs = np.nonzero(area)
    x0, x1, y0, y1 = xs.min() - pad, xs.max() + pad, ys.min() - pad, ys.max() + pad
    across = min(max(x1 - x0, (y1 - y0) * wide, least), w)
    x = np.clip((x0 + x1 - across) / 2, 0, w - across)
    y = np.clip((y0 + y1 - across / wide) / 2, 0, h - across / wide)
    return tuple(round(float(v)) for v in (x, y, x + across, y + across / wide))


def alert(overlay, history, number, after=None):
    """The picture for an alert about the problem that a look found: before it, after it,
    and marked, all of the same area. The first two are as the camera saw them."""
    after = after or history.after(number) or history.looks[-1]
    area = history.problem(after, history.looks[max(0, number - history.dropped)].failed)
    if not area.any():
        area[:] = True
    box, before = box_around(area), history.before(number, area)
    look, size = history.full(after), (1280, 640)
    clock = lambda x: time.strftime("%H:%M:%S", time.localtime(x.time))
    panels = [(look.image.crop(box), f"after, {clock(look)}"),
              (overlay.draw(look, box=box), "marked")]
    if before is not None:
        panels.insert(0, (history.full(before).image.crop(box), f"before, {clock(before)}"))
    page = Image.new("RGB", (size[0], len(panels) * (size[1] + 8) - 8), "white")
    for i, (im, text) in enumerate(panels):
        im = im.resize(size, Image.LANCZOS)
        write(ImageDraw.Draw(im), (18, 12), text, 36)
        page.paste(im, (0, i * (size[1] + 8)))
    return page


def main():
    ap = replay.arguments(__doc__)
    ap.add_argument("--at", required=True, metavar="HHMMSS", help="the time of the still")
    ap.add_argument("--warm", type=float, default=3.0, metavar="MINUTES",
                    help="how long before it to start the checks (default 3)")
    ap.add_argument("--alert", action="store_true",
                    help="the alert's picture for the first problem found from --at on")
    ap.add_argument("--xray", action="store_true",
                    help="see through the supports, to the parts that they hide")
    ap.add_argument("--progress", action="store_true",
                    help="draw the layer's lines that are already printed in the filament's color")
    ap.add_argument("-o", "--out", default="view.jpg")
    args = ap.parse_args()
    job = Job(toolpath.read_text(args.gcode), Camera.load(args.camera))
    lib = toolhead.Library.load(args.toolhead)
    drawing, history = Overlay(job, args.progress), History(job)
    at = replay.moment(args.recording, args.at)
    where, found = progress.Progress(lib, job.path), None
    plate = empty_plate.EmptyPlate.of_job(job, args.plates)
    for r, look in replay.looks(job, lib, args.recording, at - 60 * args.warm, plate=plate):
        if look is None:
            continue
        if args.alert:
            number = history.add(look)
            if found is None and look.time >= at and look.problem:
                found = number
            after = None if found is None else history.after(found)
            if after is not None:
                alert(drawing, history, found, after).save(args.out, quality=93)
                break
        else:
            skip = [i for i, n in job.names.items() if n in look.skipped]
            moment = where.add(look.image, look.time, look.layer + 1, skip)
            if look.time >= at:
                drawing.view(look, moment, xray=args.xray).save(args.out, quality=93)
                break
    else:
        sys.exit("the recording has no such still" if not args.alert else "no problem found")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
