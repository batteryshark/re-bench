/* Draws every SNR source picture as PPM: art DIR. All artwork is original and
   procedural. Only + - * / and sqrt are used on doubles, so output is repeatable. */
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "../src/font.h"

typedef struct { double r, g, b; } rgb;
static rgb px[65536];
static int W, H;
static uint32_t seed;

static rgb C(int hex) { rgb c = { hex >> 16, hex >> 8 & 255, hex & 255 }; return c; }
static rgb mix(rgb a, rgb b, double t)
{
    t = t < 0 ? 0 : t > 1 ? 1 : t;
    a.r += (b.r - a.r) * t; a.g += (b.g - a.g) * t; a.b += (b.b - a.b) * t;
    return a;
}
static double rnd(void) { seed = seed * 1103515245u + 12345u; return (seed >> 16 & 32767) / 32768.0; }
static void start(int w, int h, uint32_t s) { W = w; H = h; seed = s; }
static void blend(int x, int y, rgb c, double a)
{
    if (x >= 0 && y >= 0 && x < W && y < H && a > 0) px[y * W + x] = mix(px[y * W + x], c, a);
}
/* sine of a quarter-turn count, by a parabola pair: smooth enough for drawing */
static double wave(double q)
{
    double t = q - 4 * floor(q / 4), s = 1;
    if (t > 2) { t -= 2; s = -1; }
    t = t * (2 - t);
    return s * t * (0.775 + 0.225 * t);
}

static void sky(rgb top, rgb bottom)
{
    int x, y;
    for (y = 0; y < H; y++) for (x = 0; x < W; x++) px[y * W + x] = mix(top, bottom, y / (H - 1.0));
}

static void ball(double cx, double cy, double r, rgb light, rgb dark)
{
    int x, y;
    for (y = (int)(cy - r) - 1; y <= cy + r + 1; y++) for (x = (int)(cx - r) - 1; x <= cx + r + 1; x++) {
        double dx = x + .5 - cx, dy = y + .5 - cy, d = sqrt(dx * dx + dy * dy);
        double hx = dx + r * .35, hy = dy + r * .4;
        blend(x, y, mix(light, dark, sqrt(hx * hx + hy * hy) / (r * 1.35)), r + .5 - d > 1 ? 1 : r + .5 - d);
    }
}

/* leaf from (x0,y0) to (x1,y1), widest in the middle, with a pale midrib */
static void leaf(double x0, double y0, double x1, double y1, double wide, rgb c)
{
    double dx = x1 - x0, dy = y1 - y0, n = dx * dx + dy * dy, l = sqrt(n);
    int x, y;
    for (y = 0; y < H; y++) for (x = 0; x < W; x++) {
        double t = ((x - x0) * dx + (y - y0) * dy) / n, d = ((x - x0) * dy - (y - y0) * dx) / l, e;
        if (t < 0 || t > 1) continue;
        e = wide * 4 * t * (1 - t) - fabs(d);
        blend(x, y, mix(c, C(0x04140c), d > 0 ? .35 : 0), e);
        if (e > 0) blend(x, y, C(0xa8d878), .5 * (1 - fabs(d)));
    }
}

static void box(int x0, int y0, int w, int h, rgb c, double a)
{
    int x, y;
    for (y = y0; y < y0 + h; y++) for (x = x0; x < x0 + w; x++) blend(x, y, c, a);
}

static void text(int x, int y, int s, const char *str, rgb top, rgb bottom)
{
    for (; *str; str++, x += 6 * s) {
        int r, c;
        for (r = 0; r < 7 * s; r++) for (c = 0; c < 5 * s; c++)
            if (font[*str - ' '][r / s] >> (4 - c / s) & 1) blend(x + c, y + r, mix(top, bottom, r / (7.0 * s)), 1);
    }
}
static void centred(int y, int s, const char *str, rgb a, rgb b)
{
    int x = (W - (6 * (int)strlen(str) - 1) * s) / 2;
    text(x + (s + 1) / 2, y + (s + 1) / 2, s, str, C(0x04100c), C(0x04100c));
    text(x, y, s, str, a, b);
}

/* a snake along a wave, tail first, head at the right end */
static void snake(double x0, double x1, double y, double amp, double turns, double r, rgb light, rgb dark)
{
    int i, n = (int)((x1 - x0) * 1.2);
    double hx = 0, hy = 0;
    for (i = 0; i <= n; i++) {
        double t = i / (double)n, w = r * (t < .35 ? .25 + .75 * t / .35 : 1);
        int band = i % 22 < 7;
        hx = x0 + (x1 - x0) * t; hy = y + amp * wave(turns * 4 * t);
        ball(hx, hy, w, band ? C(0xffe070) : light, band ? C(0xa05010) : dark);
    }
    box((int)(hx + r * 1.3), (int)hy + 1, (int)r, 2, C(0xe02838), 1);
    box((int)(hx + r * 2.2), (int)hy - 1, 3, 2, C(0xe02838), 1);
    box((int)(hx + r * 2.2), (int)hy + 3, 3, 2, C(0xe02838), 1);
    ball(hx + 2, hy, r * 1.35, light, dark);
    ball(hx + r * .5, hy - r * .5, r * .42, C(0xffffff), C(0xd0d0c0));
    ball(hx + r * .65, hy - r * .5, r * .2, C(0x101010), C(0x000000));
}

static void apple(double x, double y, double r)
{
    box((int)x, (int)(y - r * 1.5), 2, (int)(r * .8), C(0x603818), 1);
    leaf(x + 1, y - r, x + r * 1.3, y - r * 1.6, r * .3, C(0x58b030));
    ball(x, y, r, C(0xff7058), C(0x900818));
}

static void speckle(double amount)
{
    int i;
    for (i = 0; i < W * H; i++) {
        double d = (rnd() - .5) * amount;
        px[i].r += d; px[i].g += d; px[i].b += d * .7;
    }
}

static void title(void)
{
    int i;
    start(320, 200, 7);
    sky(C(0x102848), C(0x2f7a4c));
    ball(256, 58, 34, C(0x486c70), C(0x305c58));
    ball(256, 58, 26, C(0xfff4c0), C(0xf0b860));
    for (i = 0; i < 26; i++) {
        double x = i * 13 + rnd() * 8, tall = 24 + rnd() * 26;
        leaf(x, 204, x + rnd() * 30 - 15, 204 - tall, 3 + rnd() * 2, mix(C(0x0c4028), C(0x2c8c3c), rnd()));
    }
    leaf(-6, -4, 74, 40, 11, C(0x1c7038)); leaf(-6, 6, 44, 74, 9, C(0x28883c));
    leaf(326, -6, 262, 24, 9, C(0x1c7038)); leaf(326, 8, 292, 70, 8, C(0x28883c));
    snake(20, 262, 137, 15, 2.5, 9, C(0x90e048), C(0x186828));
    apple(299, 138, 10);
    centred(30, 8, "SNAKE", C(0xfff8b0), C(0xf08028));
    centred(98, 2, "A GARDEN GAME IN DOS", C(0xffffff), C(0xd0f0e0));
    box(0, 176, 320, 24, C(0x04140c), .75);
    centred(184, 1, "EAT APPLES. MISS THE WALLS. MISS YOURSELF.", C(0xffffff), C(0xffffff));
}

static void field(void)
{
    int x, y, i;
    start(304, 176, 21);
    for (y = 0; y < H; y++) for (x = 0; x < W; x++)
        px[y * W + x] = (x / 16 + y / 16) & 1 ? C(0x28502c) : C(0x305c30);
    speckle(16);
    for (i = 0; i < 70; i++) {
        double cx = rnd() * W, cy = rnd() * H;
        leaf(cx, cy, cx + rnd() * 12 - 6, cy - 5 - rnd() * 7, 1.4, C(0x4c8838));
    }
    for (i = 0; i < 9; i++) {
        double cx = rnd() * W, cy = rnd() * H;
        ball(cx, cy, 2.5, C(0xc0b0e8), C(0x7060a8));
        ball(cx, cy, 1, C(0xffe880), C(0xe0c040));
    }
}

static void help(void)
{
    static const char *line[] = { "ARROW KEYS STEER", "P PAUSES THE GAME", "ESC LEAVES",
                                  "EVERY 5 APPLES", "IT GETS FASTER" };
    int i;
    start(256, 160, 5);
    sky(C(0xf0dca8), C(0xd8b478));
    speckle(10);
    box(0, 0, 256, 5, C(0x884820), 1); box(0, 155, 256, 5, C(0x884820), 1);
    box(0, 0, 5, 160, C(0x884820), 1); box(251, 0, 5, 160, C(0x884820), 1);
    centred(14, 3, "HOW TO PLAY", C(0xd04820), C(0x801818));
    for (i = 0; i < 5; i++) {
        apple(24, 53 + i * 17, 4);
        text(38, 49 + i * 17 - (i ? 0 : 5), 1 + (i < 1), line[i], C(0x302010), C(0x402818));
    }
    snake(160, 222, 118, 9, 1.5, 6, C(0x70c0f0), C(0x183888));
}

static void over(void)
{
    int i;
    start(160, 120, 99);
    sky(C(0x481048), C(0x901c28));
    for (i = 0; i < 40; i++) ball(rnd() * 160, rnd() * 60, .7 + rnd() * .5, C(0xffe8d0), C(0xc09090));
    ball(80, 66, 25, C(0xf0e8d8), C(0xa89888));
    box(68, 82, 24, 14, C(0xc8bca8), 1);
    for (i = 0; i < 4; i++) box(72 + i * 5, 88, 1, 8, C(0x403038), 1);
    ball(71, 66, 6, C(0x281028), C(0x100810)); ball(89, 66, 6, C(0x281028), C(0x100810));
    snake(8, 128, 100, 5, 2, 4, C(0x90e048), C(0x186828));
    centred(10, 2, "GAME OVER", C(0xffffff), C(0xffb060));
}

/* Diagnostics. blocks: each 8x8 block one flat, distinct colour. */
static void blocks(void)
{
    int x, y;
    start(40, 24, 1);
    for (y = 0; y < H; y++) for (x = 0; x < W; x++) {
        int n = y / 8 * 5 + x / 8;
        rgb c = { 20 + n * 53 % 216, 20 + n * 97 % 216, 20 + n * 149 % 216 };
        px[y * W + x] = c;
    }
}

/* chroma: nearly constant luma, so all structure sits in the two colour channels. */
static void chroma(void)
{
    int x, y;
    start(64, 48, 1);
    for (y = 0; y < H; y++) for (x = 0; x < W; x++) {
        double cb = 52 * wave(x * x / 90.0) , cr = y < 24 ? 60 * wave(y / 3.0 + x / 16.0) : (x / 4 + y / 3) & 1 ? 55 : -45;
        rgb c = { 128 + 1.402 * cr, 128 - .344 * cb - .714 * cr, 128 + 1.772 * cb };
        px[y * W + x] = c;
    }
}

/* detail: hard edges, noise, single lines and saturated corners, taller than wide. */
static void detail(void)
{
    int x, y;
    start(72, 104, 1234);
    for (y = 0; y < H; y++) for (x = 0; x < W; x++) {
        rgb c;
        if (y < 24) c = (x ^ y) & 1 ? C(0xffffff) : C(0x000000);
        else if (y < 48) { c.r = rnd() * 255; c.g = rnd() * 255; c.b = rnd() * 255; }
        else if (y < 72) c = x % 9 == 4 ? C(0xff0000) : y % 7 == 3 ? C(0x0000ff) : C(0x00ff00);
        else c = mix(C(0x000040), C(0xffffc0), (x + 3 * (y - 72)) / 168.0);
        px[y * W + x] = c;
    }
}

static void save(const char *dir, const char *name)
{
    char path[1024];
    int i;
    FILE *f;
    snprintf(path, sizeof path, "%s/%s.ppm", dir, name);
    if (!(f = fopen(path, "wb"))) { perror(path); exit(1); }
    fprintf(f, "P6\n%d %d\n255\n", W, H);
    for (i = 0; i < W * H; i++) {
        double v[3] = { px[i].r, px[i].g, px[i].b };
        int k;
        for (k = 0; k < 3; k++) fputc(v[k] < 0 ? 0 : v[k] > 255 ? 255 : (int)(v[k] + .5), f);
    }
    if (fclose(f)) { perror(path); exit(1); }
}

int main(int argc, char **argv)
{
    if (argc != 2) { fprintf(stderr, "usage: art DIR\n"); return 2; }
    title();  save(argv[1], "TITLE");
    field();  save(argv[1], "FIELD");
    help();   save(argv[1], "HELP");
    over();   save(argv[1], "OVER");
    blocks(); save(argv[1], "BLOCKS");
    chroma(); save(argv[1], "CHROMA");
    detail(); save(argv[1], "DETAIL");
    return 0;
}
