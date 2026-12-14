#!/usr/bin/env python3
"""The live page's pictures of a print (live_page.py): the synthetic view, the print as
its G-code has it, seen from the camera's place in the chamber's light; and the
composite, a still with the parts seen through their supports, and the camera's own
picture and the synthetic view as small windows in its top corners.

They are drawn in a process of their own, at a low priority, so that the checks never wait
on them. live_page.py starts it:

    composite.py     # reads requests from stdin, writes pictures to stdout

What a layer's pictures share (its surfaces, their light, and the synthetic view without
the moment's marks) is worked out once a layer, which takes a few seconds. Then each
still takes well under a second. Needs the C renderer (render_fast.py).
"""
import dataclasses
import io
import os
import pickle
import struct
import sys
import threading
import time

import numpy as np
from PIL import Image, ImageDraw
from scipy import ndimage as ndi

import checks
import lighting
import overlay
import progress
import render_fast
import toolhead
from camera import Camera
from job import Job
from lighting import Surface, arriving, points_of, screen, shadow_maps
from overlay import GREEN, RED, S, WIDE, WINDOW, YELLOW, write

EXPOSURE = 0.42  # of the camera's: a light gray filament shows nearly white
SUPPORTS = 1.5  # how much lighter than the parts the supports are, in the synthetic view
BODY = 0.4  # the supports' opacity in the synthetic view
FINGERS = 0.5  # how strong the lines between a support's fingers are, at most
WHITE = np.array((238, 238, 238), np.float32)
CLOSE = 3  # layers that a live still's own Layer may be ahead of the one it is drawn with
SIZE = WIDE, WIDE * 9 // 16  # the pictures sent back
QUALITY = 88  # theirs, as JPEGs
EDGE = (90, 96, 110)  # the small windows' frames


def soft(mask, s=1.2):
    return ndi.gaussian_filter(mask.astype(np.float32), s)[..., None]


def smooth(x, a, b):
    x = np.clip((x - a) / (b - a), 0, 1)
    return x * x * (3 - 2 * x)


def support_lines(held, rays, behind):
    """How strongly to draw a line at each pixel of the supports: strong where one ends or
    passes well in front of something, faint at the small steps between its fingers and
    where it turns away, and all of it weaker with distance."""
    d = np.where(held.cov, ndi.median_filter(np.where(held.cov, held.depth, 1e4), 3), 1e4).astype(np.float32)
    step = np.zeros_like(d)
    # A step, leaving out the surface's own slope:
    for y, x in ((0, 1), (1, 0), (1, 1), (1, -1)):
        a, b = np.roll(d, (y, x), (0, 1)), np.roll(d, (-y, -x), (0, 1))
        step = np.maximum(step, np.clip(a - d, -30, 30) + np.clip(b - d, -30, 30))
    seen = held.cov & (held.depth < behind + 0.5)
    if not seen.any():
        return np.zeros_like(d)
    near, far = np.percentile(held.depth[seen], (2, 98))
    close = 1 - 0.6 * np.clip((held.depth - near) / max(far - near, 1), 0, 1)
    close = np.where(held.cov, close, 0)
    w = np.where(seen, 0.75 * smooth(step, 0.25, 2.0) + 0.25 * smooth(step, 2.0, 10.0), 0) * close
    facing = np.where(seen, np.clip(np.abs((held.normal * rays).sum(-1)), 0, 1), 0)
    # Fingers blend into each other without a step, but their sides are tilted more than
    # what is around them.
    share = np.maximum(ndi.gaussian_filter(seen.astype(np.float32), 6), 1e-3)
    tilt = ndi.gaussian_filter(facing, 6) / share - ndi.gaussian_filter(facing, 0.7)
    inner = ndi.binary_erosion(seen, iterations=4)
    fold = np.where(seen, 0.6 * (1 - facing) ** 2.2, 0)
    fold = np.maximum(fold, np.where(inner, FINGERS * smooth(tilt, 0.03, 0.22), 0)) * close
    # The strongest lines are three pixels wide, the rest one.
    wide = np.clip((ndi.maximum_filter(w, 3) - 0.6) * 2.2, 0, 1)
    return np.maximum(np.maximum(ndi.gaussian_filter(w, 0.5) * 1.25, wide), fold).clip(0, 1)


class Layer:
    """What a layer's pictures share: its surfaces in the chamber's light, the supports'
    outlines, the parts' outlines, and the synthetic view without the moment's marks."""

    def __init__(self, d, layer):
        """d: the Drawing."""
        job, cam, rays, threads = d.job, d.cam, d.rays, d.threads
        self.layer = layer
        part, held = (Surface(cam, s, layer, rays, b, 0.12, 2, threads)
                      for s, b in ((job.bare, 0.8), (job.supports, 1.0)))
        self.figure = np.zeros((*part.cov.shape, 3), np.float32)
        self.held_lit = np.zeros_like(self.figure)
        self.filled = self.figure
        shown = part if part.cov.any() else held
        if shown.cov.any():
            maps = shadow_maps([job.bare], layer, points_of(cam, shown, rays, shown.cov).mean(0), threads)
            if part.cov.any():
                pts, n, view = points_of(cam, part, rays, part.cov), part.normal[part.cov], -rays[part.cov]
                a = arriving(pts, n, None, layer, None, 0.8, maps=maps)
                a[:, -2] *= np.clip(0.25 + 0.9 * (n * view).sum(1) ** 2 + 0.25 * n[:, 2], 0.1, 1.3)
                self.figure[part.cov] = screen(EXPOSURE * a @ d.power)
                near = ndi.distance_transform_edt(~part.cov, return_distances=False, return_indices=True)
                self.filled = self.figure[tuple(near)] * d.tint
            if held.cov.any():  # the supports in the same light, for the synthetic view
                pts, n = points_of(cam, held, rays, held.cov), held.normal[held.cov]
                b = arriving(pts, n, None, layer, None, 0.8, maps=maps)
                b[:, -2] *= np.clip(0.3 + 0.7 * n[:, 2], 0.2, 1)
                self.held_lit[held.cov] = screen(SUPPORTS * EXPOSURE * b @ d.power)
        behind = np.where(part.cov, part.depth, 1e4)
        self.part, self.held = part, held
        self.front = held.cov & (held.depth < behind - 0.4)
        self.held_lines = support_lines(held, rays, behind)
        # job.scene's cache isn't safe to fill from two threads, so not through it.
        self.scene = job._draw(layer, S, job.bare)
        self.bases = self.unmarked(d)

    def to_come(self, d):
        """For lines one and three pixels wide: how strongly to draw the outline of the
        parts above the layer, and their folds, at each pixel. None at the last layer."""
        top = d.job.tp.layers
        if self.layer >= top:
            return None
        s = Surface(d.cam, d.job.bare, top, d.rays, 0.8, 0.12, 2, d.threads, self.layer + 1, self.layer)
        if not s.cov.any():
            return None
        away = np.where(s.cov, s.depth, 1e4)
        thin = s.cov & (ndi.maximum_filter(away, 3) - away > 2.5)
        facing = np.abs((s.normal * d.rays).sum(-1))
        fold, ahead = s.cov * (0.04 + 0.5 * (1 - facing) ** 3), np.where(self.part.cov, self.part.depth, 1e4)
        out = []
        for edge in (thin, ndi.binary_dilation(thin)):
            k = np.maximum(fold, np.clip(soft(edge, 0.7)[..., 0], 0, 1) * 0.95)
            out.append((k * (np.where(edge, 0, away) < ahead))[..., None])
        return out

    def unmarked(self, d):
        """The synthetic view without the moment's marks, with lines one and three pixels
        wide: the plate, the parts, their supports partly see-through, and the outline of
        what is still to come."""
        cam, rays = d.cam, d.rays
        far = (-d.job.height(self.layer) - cam.z) / np.minimum(rays[..., 2], -1e-6)
        xy = np.array([cam.x, cam.y]) + far[..., None] * rays[..., :2]
        on = (rays[..., 2] < -1e-4) & (xy > 0).all(-1) & (xy < 256).all(-1)
        a = np.zeros((*on.shape, 3), np.float32) + (17, 19, 24)
        a[on] = (46, 49, 56)
        a[on & (np.abs(xy / 32 - np.round(xy / 32)) * 32 < 0.3).any(-1)] = (66, 70, 80)
        a[self.part.cov] = self.figure[self.part.cov]
        facing = np.abs((self.held.normal * rays).sum(-1))
        k = (self.front * BODY)[..., None]
        # Brightest down the middle and darker toward the sides, so that they look round.
        a = a * (1 - k) + (self.held_lit * 0.75 + 70) * (0.15 + 1.1 * facing ** 1.8)[..., None] * k
        come, out = self.to_come(d), []
        for bold in (0, 1):
            k = (ndi.maximum_filter(self.held_lines, 3) if bold else self.held_lines)[..., None] * 0.95
            b = a * (1 - k) + 230 * k
            if come:
                b = b * (1 - come[bold]) + 225 * come[bold]
            out.append(b.clip(0, 255).astype(np.uint8))
        return out


class Drawing:
    def __init__(self, job, power, threads=6):
        """power: the chamber's lights (lighting.load)."""
        self.job, self.power, self.threads = job, power, threads
        # The page shows several stills of each layer, so the layer's lines take the
        # filament's color as they are printed.
        self.over = overlay.Overlay(job, progress=True)
        self.cam = self.over.cam
        v, u = np.mgrid[0:self.cam.height, 0:self.cam.width]
        self.rays = self.cam.rays(u + 0.5, v + 0.5).astype(np.float32)
        color = np.array(self.over.color, np.float32)
        # The filament's hue, for a part seen through supports
        self.tint = color / max(color.max(), 1)
        # ahead: (layer, its thread, a list for its Layer)
        self.now, self.ahead = None, None
        self.close = 0  # see at()

    def at(self, layer):
        """The Layer to draw a layer's stills with: its own, or, with self.close set,
        one up to that many layers before it, while its own is worked out in the
        background."""
        layer = max(1, layer)  # before the first layer is done, as it will be
        self.adopt(layer)
        if self.now and self.now.layer == layer:
            return self.now
        if self.now and 0 < layer - self.now.layer <= self.close:
            self.prepare(layer)
            return self.now
        if self.ahead and self.ahead[0] == layer:
            self.ahead[1].join()
            self.adopt(layer)
            if self.now and self.now.layer == layer:
                return self.now
        self.now = Layer(self, layer)
        return self.now

    def adopt(self, layer):
        """Take up the Layer worked out in the background, if it is done and isn't past
        layer."""
        if self.ahead and not self.ahead[1].is_alive() and self.ahead[2]:
            got = self.ahead[2][0]
            if got.layer <= layer and (self.now is None or got.layer > self.now.layer):
                self.now = got

    def prepare(self, layer):
        """Start working out a layer's Layer in the background, for when it comes. One
        at a time."""
        layer = max(1, layer)
        if self.now and self.now.layer >= layer:
            return
        if self.ahead and (self.ahead[1].is_alive() or self.ahead[0] == layer and self.ahead[2]):
            return
        box = []

        def work():
            try:
                box.append(Layer(self, layer))
            except Exception:  # at() then works it out itself, and shows why
                import traceback
                traceback.print_exc()

        t = threading.Thread(target=work, daemon=True)
        t.start()
        self.ahead = layer, t, box

    def synthetic(self, layer, moment=None, bold=False, skipped=()):
        """The print from its G-code alone, at a layer, with the layer's lines and a mark
        over the nozzle at a moment if one is given. bold: for a picture that will be made
        small; skipped: the names of the parts being skipped, whose lines are left out."""
        im = Image.fromarray(self.at(layer).bases[int(bold)])
        if moment is not None:
            d = ImageDraw.Draw(im)
            self.over.lines(d, moment, skipped, 4)
            u, v = self.over.project(moment[1].at(moment[0])[0][None])[0]
            d.polygon(((u, v), (u - 16, v - 40), (u + 16, v - 40)), fill=YELLOW)
        return im

    def xray(self, look, moment):
        """The still with the supports outlined, the parts showing through them, and the
        layer's lines; a part that failed or was skipped as a red ghost."""
        now, over = self.at(look.layer), self.over
        head = over.head(moment[1], moment[0])
        body = np.zeros(head.shape, bool)
        for name, (cov, _) in now.scene.items():
            if name not in look.gone:
                body |= cov
        body, front = body & ~head, now.front & ~head
        shot = np.asarray(look.image.resize(over.size, Image.LANCZOS)).astype(np.float32)
        a = shot * 0.32
        for mask, paint in ((front & ~body, shot * 0.3), (body & ~front, shot),
                            (body & front, now.filled * 1.05)):
            k = soft(mask)
            a = a * (1 - k) + paint * k
        # What is out of place stays as bright as the camera saw it, to be made out.
        if look.marks.any():
            k = soft(over.marked(look.marks)[1])
            a = a * (1 - k) + shot * k
        k = (now.held_lines * ~head)[..., None] * 0.95
        a = a * (1 - k) + WHITE * k
        for name in look.gone:
            if name in now.scene:
                over.ghost(a, name, dataclasses.replace(look, layer=now.layer))
        a[over.outlines(now.scene, look.gone) & ~head] = GREEN
        im = Image.fromarray(a.clip(0, 255).astype(np.uint8))
        over.lines(ImageDraw.Draw(im), moment, look.skipped)
        a = np.asarray(im).copy()
        a[ndi.binary_dilation(head, iterations=5) & ~head] = YELLOW
        im = over.mark(Image.fromarray(a), look.marks)
        u, v = over.project(moment[1].at(moment[0])[0][None])[0]
        ImageDraw.Draw(im).ellipse((u - 12, v - 12, u + 12, v + 12), outline=YELLOW, width=5)
        return im

    def page(self, look, moment):
        """The composite: the X-ray view, with the camera's picture and the synthetic view
        as small windows, and what the checks make of the still."""
        page = self.xray(look, moment).resize(SIZE, Image.LANCZOS)
        small = WINDOW, round(WINDOW * SIZE[1] / SIZE[0])
        d = ImageDraw.Draw(page)
        for im, x, text in ((look.image, 0, "Camera"),
                            (self.synthetic(look.layer, moment, True, look.skipped), WIDE - WINDOW,
                             "Expected, from the G-code")):
            page.paste(im.resize(small, Image.LANCZOS), (x, 0))
            d.rectangle((x, 0, x + small[0] - 1, small[1] - 1), outline=EDGE, width=2)
            write(d, (x + WINDOW - 14, small[1] - 12), text, 24, anchor="rs")
        down = sorted(look.gone - look.skipped)
        standing = len(self.job.checked) - len(look.gone)
        if down:
            lines = [(f"Part failed: {', '.join(down)}", 56, RED)]
        elif any(v is not None for v in look.scores.values()):
            lines = [(f"{standing} part{'s' * (standing != 1)} in place", 56, "white")]
        else:  # the checks leave out the first layers
            lines = [("First layers", 56, "white")]
        if look.marks.any() and not down:
            lines.append(("Something out of place", 48, RED))
        clock = time.strftime("%H:%M", time.localtime(look.time))
        y = 36
        for text, size, color in (*lines, (f"Layer {look.layer + 1} of {self.job.tp.layers},  {clock}", 32, "white")):
            write(d, (WIDE / 2, y), text, size, color, anchor="ma")
            y += round(1.35 * size) + 6
        return page


def jpeg(im):
    out = io.BytesIO()
    im.convert("RGB").save(out, "JPEG", quality=QUALITY)
    return out.getvalue()


def send(pipe, message):
    data = pickle.dumps(message, pickle.HIGHEST_PROTOCOL)
    pipe.write(struct.pack(">Q", len(data)) + data)
    pipe.flush()


def receive(pipe):
    """The next message, or None at the end."""
    head = pipe.read(8)
    if len(head) < 8:
        return None
    n = struct.unpack(">Q", head)[0]
    data = pipe.read(n)
    if len(data) < n:
        return None
    return pickle.loads(data)


def look_of(info, image, size):
    """A checks.Look for a still, from what the checks made of it (or of the last still
    they judged): scores, gone, skipped, and marks (np.packbits, or None)."""
    h, w = size
    marks = np.zeros((h, w), bool)
    if info.get("marks") is not None:
        marks = np.unpackbits(info["marks"], count=h * w).reshape(h, w).astype(bool)
    return checks.Look(info["time"], info["layer"] - 1, image, np.zeros((h, w), bool),
                       dict(info.get("scores") or {}), frozenset(info.get("gone") or ()),
                       frozenset(info.get("skipped") or ()), marks)


def serve(inp, out):
    """Answer requests until the input ends. The first gives the job: gcode (its text),
    camera and library (paths), lights (a path, or None for lighting.load's), threads.
    Then each is one of:

    dict(kind="start", layer=...): the synthetic view at the printer's layer, with no
        moment's marks.
    dict(kind="draw", stills=[...], look=...): take in stills (time, layer, skip, jpeg),
        the printer's layer and the label IDs being skipped, oldest first, and draw the
        last; look as look_of's.

    Each answer is a dict: synthetic and composite (JPEGs, or None), layer, time, and
    took (s), or else error."""
    first = receive(inp)
    threads = int(first.get("threads") or os.cpu_count() or 4)
    render_fast.use(threads)
    t = time.time()
    job = Job(first["gcode"], Camera.load(first["camera"]))
    power, source = lighting.load(first.get("lights"))
    drawing = Drawing(job, power, threads)
    where = progress.Progress(toolhead.Library.load(first["library"]), job.path)
    send(out, dict(ready=True, lights=str(source), took=time.time() - t))
    while (req := receive(inp)) is not None:
        t = time.time()
        try:
            drawing.close = 0 if req["kind"] == "start" else CLOSE
            if req["kind"] == "start":
                layer = max(1, req.get("layer") or 1)
                answer = dict(synthetic=jpeg(drawing.synthetic(layer - 1).resize(SIZE, Image.LANCZOS)),
                              composite=None, layer=layer, time=time.time())
            else:
                for s in req["stills"]:
                    image = Image.open(io.BytesIO(s["jpeg"])).convert("RGB")
                    moment = where.add(image, s["time"], s["layer"], s["skip"])
                look = look_of(req["look"], image, (job.cam.height, job.cam.width))
                view = drawing.synthetic(look.layer, moment, skipped=look.skipped)
                answer = dict(synthetic=jpeg(view.resize(SIZE, Image.LANCZOS)),
                              composite=jpeg(drawing.page(look, moment)), layer=s["layer"], time=s["time"])
                # The next layer's Layer, worked out while the printer is on this one
                if drawing.now.layer >= look.layer:
                    drawing.prepare(look.layer + 1)
        except Exception as e:
            answer = dict(error=repr(e))
            import traceback
            traceback.print_exc()
        answer["took"] = time.time() - t
        send(out, answer)


if __name__ == "__main__":
    try:
        os.nice(10)  # the checks come first
    except OSError:
        pass
    pipe_in, pipe_out = sys.stdin.buffer, sys.stdout.buffer
    sys.stdout = sys.stderr  # nothing else may write to the answers' pipe
    serve(pipe_in, pipe_out)
