/* The renderer's inner loop: every printed line as points on its top and both sides, put
 * through the camera and into a depth buffer. Same geometry as
 * render_layer.surface_points and render, but a point at a time, so nothing but the
 * picture is kept in memory.
 *
 *   gcc -O3 -march=native -ffast-math -fno-finite-math-only -fopenmp -shared -fPIC \
 *       render_fast.c -o build/render_fast.so -lm
 *
 * render_fast.py builds it when it is first imported.
 */
#include <math.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

typedef struct { float depth, height, shade, unused; } Pixel;

typedef struct {
    double pos[3], right[3], down[3], fwd[3]; /* the camera */
    double u0, v0;
    const float *lens; /* pixels from the middle per unit of tan(angle), by tan^2 */
    int64_t entries;
    double top; /* the last entry's tan^2 */
    int64_t w, h;
} View;

static void lines(const View *c, int64_t from, int64_t to, const float *x0, const float *y0,
                  const float *x1, const float *y1, const float *z, const float *width,
                  const float *height, double nozzle, double step, int rows, Pixel *out) {
    const float per = (float)((c->entries - 1) / c->top), u0 = c->u0 - 0.5, v0 = c->v0 - 0.5;
    const float top = c->top;
    const int w = c->w, h = c->h;
    const double light[3] = {-1.0 / hypot(1.0, 0.36), 0.0, 0.36 / hypot(1.0, 0.36)};
    for (int64_t i = from; i < to; i++) {
        double dx = x1[i] - x0[i], dy = y1[i] - y0[i], len = sqrt(dx * dx + dy * dy);
        int n = len > step ? (int)ceil(len / step) : 1;
        double nx = -dy / (len + 1e-9), ny = dx / (len + 1e-9), half = width[i] / 2;
        for (int f = 0; f <= 2 * rows; f++) { /* the top, then each side, in rows */
            int s = f == 0 ? 0 : f <= rows ? 1 : 2;
            double k = s == 0 ? 0 : s == 1 ? 1 : -1;
            double below = s ? ((f - 1) % rows + 0.5) / rows : 0;
            double toward = s ? k * nx * light[0] : light[2];
            float shade = 0.3 + 0.5 * (toward > 0 ? toward : 0) + (s ? 0 : 0.3);
            float level = z[i] - nozzle - below * height[i];
            double a[3] = {x0[i] + k * nx * half - c->pos[0], y0[i] + k * ny * half - c->pos[1],
                           level - c->pos[2]};
            /* In the camera's own axes, a line stays a line. */
            float x = a[0] * c->right[0] + a[1] * c->right[1] + a[2] * c->right[2];
            float y = a[0] * c->down[0] + a[1] * c->down[1] + a[2] * c->down[2];
            float d = a[0] * c->fwd[0] + a[1] * c->fwd[1] + a[2] * c->fwd[2];
            float sx = (dx * c->right[0] + dy * c->right[1]) / n;
            float sy = (dx * c->down[0] + dy * c->down[1]) / n;
            float sd = (dx * c->fwd[0] + dy * c->fwd[1]) / n;
            for (int j = 0; j < n; j++) {
                float at = j + 0.5f, depth = d + at * sd;
                if (depth <= 1)
                    continue;
                float over = 1 / depth, tx = (x + at * sx) * over, ty = (y + at * sy) * over;
                float t2 = tx * tx + ty * ty;
                if (t2 >= top)
                    continue;
                float e = t2 * per;
                int m = (int)e;
                float r = c->lens[m] + (e - m) * (c->lens[m + 1] - c->lens[m]);
                float u = u0 + tx * r, v = v0 + ty * r;
                if (u < -1 || v < -1 || u >= w || v >= h)
                    continue;
                int px = (int)(u + 1) - 1, py = (int)(v + 1) - 1;
                for (int q = py; q < py + 2; q++)
                    for (int p = px; p < px + 2; p++)
                        if (p >= 0 && q >= 0 && p < w && q < h) {
                            Pixel *o = out + (int64_t)q * w + p;
                            if (depth < o->depth) {
                                o->depth = depth;
                                o->height = level;
                                o->shade = shade;
                            }
                        }
            }
        }
    }
}

static void clear(Pixel *p, int64_t n) {
    for (int64_t i = 0; i < n; i++)
        p[i] = (Pixel){INFINITY, NAN, 0, 0};
}

/* Lines from..to into depth, height, and shade, each w x h. rows: points across a line's
 * height on its sides; 1 is enough unless the picture is enlarged. */
void render(const View *c, int64_t from, int64_t to, const float *x0, const float *y0,
            const float *x1, const float *y1, const float *z, const float *width,
            const float *height, double nozzle, double step, int rows, int threads, float *depth,
            float *high, float *shade) {
    int64_t n = c->w * c->h;
    Pixel *all = malloc(n * threads * sizeof(Pixel));
#pragma omp parallel for num_threads(threads) schedule(static, 1)
    for (int t = 0; t < threads; t++) {
        clear(all + t * n, n);
        lines(c, from + (to - from) * t / threads, from + (to - from) * (t + 1) / threads, x0, y0,
              x1, y1, z, width, height, nozzle, step, rows, all + t * n);
    }
#pragma omp parallel for num_threads(threads) schedule(static)
    for (int64_t i = 0; i < n; i++) {
        Pixel *best = all + i;
        for (int t = 1; t < threads; t++)
            if (all[t * n + i].depth < best->depth)
                best = all + t * n + i;
        depth[i] = best->depth;
        high[i] = best->height;
        shade[i] = best->shade;
    }
    free(all);
}
