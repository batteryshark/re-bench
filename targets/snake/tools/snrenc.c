/* Deterministic SNR encoder: integer arithmetic only.
     snrenc in.ppm quality out.snr
     snrenc -train out.h in.ppm quality [in.ppm quality ...]
   -train rebuilds the code tables in src/snrhuff.h from the given pictures. */
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "../src/snr.h"
#include "../src/snrtab.h"

static uint32_t freq_dc[2][256], freq_ac[2][256];
static uint8_t bytes[1 << 20];
static uint32_t nbits;
static int training;     /* count symbols only */

static void die(const char *what) { fprintf(stderr, "snrenc: %s\n", what); exit(1); }

static void put_bits(uint32_t v, int n)
{
    while (n--) {
        if (nbits >= 8 * sizeof bytes) die("picture too complex");
        if ((v >> n) & 1) bytes[nbits / 8] |= 0x80 >> (nbits % 8);
        nbits++;
    }
}

static void put_symbol(const uint8_t *count, const uint8_t *symbol, int want)
{
    int len, i, at = 0;
    uint32_t code = 0;
    if (training) return;
    for (len = 1; len <= 15; len++, code <<= 1)
        for (i = 0; i < count[len - 1]; i++, code++)
            if (symbol[at++] == want) { put_bits(code, len); return; }
    die("symbol has no code");
}

static int width_of(int v) { int n = 0; for (v = abs(v); v; v >>= 1) n++; return n; }

static void put_value(int v, int n)
{
    if (!n) return;
    put_bits(v < 0, 1);
    put_bits((uint32_t)abs(v) & ((1u << (n - 1)) - 1), n - 1);
}

static void put_dc(int cls, int diff)
{
    int n = width_of(diff);
    freq_dc[cls][n]++;
    put_symbol(cls ? dc_count_c : dc_count_y, cls ? dc_symbol_c : dc_symbol_y, n);
    put_value(diff, n);
}

static void put_ac(int cls, int run, int v)
{
    int n = width_of(v), token = n << 4 | run;
    if (n > 11) die("coefficient out of range");
    freq_ac[cls][token]++;
    put_symbol(cls ? ac_count_c : ac_count_y, cls ? ac_symbol_c : ac_symbol_y, token);
    put_value(v, n);
}

/* cos(k*pi/16) * 2048, as in the decoder */
static int basis(int k, int n)
{
    static const int c[9] = { 2048, 2009, 1892, 1703, 1448, 1138, 784, 400, 0 };
    int a = (2 * n + 1) * k % 32;
    if (!k) return 1448;
    if (a > 16) a = 32 - a;
    return a > 8 ? -c[16 - a] : c[a];
}

static void encode_block(const int *px, int ch, uint32_t quality, int *last)
{
    int cls = ch != 0, level[64], u, v, x, y, i, run = 0;
    for (v = 0; v < 8; v++) for (u = 0; u < 8; u++) {
        /* The shipped decoder scales all three channels by the first matrix. */
        int64_t sum = 0, step = (base_y[v*8+u] * 64u + quality / 2) / quality;
        if (!step) step = 1;
        for (y = 0; y < 8; y++) for (x = 0; x < 8; x++)
            sum += (int64_t)px[y*8+x] * basis(u, x) * basis(v, y);
        step <<= 24;
        level[v*8+u] = (int)(sum < 0 ? -((step / 2 - sum) / step) : (sum + step / 2) / step);
    }
    put_dc(cls, level[0] - *last);
    *last = level[0];
    for (i = 1; i < 64; i++) {
        int k = level[scan[i]];
        if (!k) { run++; continue; }
        for (; run > 15; run -= 16) put_ac(cls, 15, 0);
        put_ac(cls, run, k);
        run = 0;
    }
    if (run) put_ac(cls, 0, 0);
}

static uint8_t *read_ppm(const char *path, int *w, int *h)
{
    FILE *f = fopen(path, "rb");
    uint8_t *p;
    if (!f || fscanf(f, "P6 %d %d 255", w, h) != 2) die("cannot read PPM");
    fgetc(f);
    if (*w <= 0 || *h <= 0 || *w % 8 || *h % 8 || *w > SNR_MAX_PIXELS / *h) die("unsupported size");
    p = malloc(*w * *h * 3);
    if (!p || fread(p, 3, *w * *h, f) != (size_t)(*w * *h)) die("short PPM");
    fclose(f);
    return p;
}

static void encode(const char *path, int quality, int *w, int *h)
{
    uint8_t *rgb = read_ppm(path, w, h);
    int last[3] = { 0, 0, 0 }, bx, by, i, ch;
    if (quality < 1 || quality > 255) die("quality must be 1..255");
    memset(bytes, 0, sizeof bytes);
    nbits = 0;
    for (by = 0; by < *h / 8; by++) for (bx = 0; bx < *w / 8; bx++) {
        int px[3][64], col = by & 1 ? *w / 8 - 1 - bx : bx;
        for (i = 0; i < 64; i++) {
            const uint8_t *p = rgb + ((by * 8 + i / 8) * *w + col * 8 + i % 8) * 3;
            px[0][i] = ((4899 * p[0] + 9617 * p[1] + 1868 * p[2] + 8192) >> 14) - 128;
            px[1][i] = (-2765 * p[0] - 5427 * p[1] + 8192 * p[2] + 8192) >> 14;
            px[2][i] = (8192 * p[0] - 6860 * p[1] - 1332 * p[2] + 8192) >> 14;
        }
        for (ch = 0; ch < 3; ch++) encode_block(px[ch], ch, quality, &last[ch]);
    }
    free(rgb);
}

/* Print one canonical code, at most 15 bits, giving every listed symbol a code. */
static void print_code(FILE *f, const char *kind, char cls, const uint32_t *freq, const int *sym, int n)
{
    int len[256], i, j, l, longest, count[16] = { 0 };
    uint32_t w[256];
    for (i = 0; i < n; i++) w[i] = freq[sym[i]] * 4 + 1;
    do {
        uint64_t node[512];
        int parent[512], m = n;
        for (i = 0; i < n; i++) node[i] = w[i];
        for (i = 0; i < 2 * n - 1; i++) parent[i] = -1;
        while (m < 2 * n - 1) {
            int pick[2] = { -1, -1 };
            for (j = 0; j < 2; j++) {
                for (i = 0; i < m; i++)
                    if (parent[i] < 0 && (pick[j] < 0 || node[i] < node[pick[j]])) pick[j] = i;
                parent[pick[j]] = m;
            }
            node[m] = node[pick[0]] + node[pick[1]];
            m++;
        }
        for (longest = i = 0; i < n; i++) {
            for (len[i] = 0, j = i; parent[j] >= 0; j = parent[j]) len[i]++;
            if (len[i] > longest) longest = len[i];
        }
        for (i = 0; i < n; i++) w[i] = (w[i] + 1) / 2;
    } while (longest > 15);
    for (i = 0; i < n; i++) count[len[i]]++;
    fprintf(f, "static const uint8_t %s_count_%c[15] = {", kind, cls);
    for (l = 1; l <= 15; l++) fprintf(f, "%s%d", l > 1 ? ", " : " ", count[l]);
    fprintf(f, " };\nstatic const uint8_t %s_symbol_%c[%d] = {", kind, cls, n);
    for (j = 0, l = 1; l <= 15; l++) for (i = 0; i < n; i++)
        if (len[i] == l) fprintf(f, "%s0x%02X,", j++ % 12 ? " " : "\n    ", sym[i]);
    fprintf(f, "\n};\n");
}

static void train(int argc, char **argv)
{
    int i, w, h, dc[13], ac[256], n = 0, run;
    FILE *f;
    training = 1;
    for (i = 3; i + 1 < argc; i += 2) encode(argv[i], atoi(argv[i+1]), &w, &h);
    for (i = 0; i < 13; i++) dc[i] = i;
    ac[n++] = TOKEN_END;
    ac[n++] = TOKEN_SKIP;
    for (i = 1; i <= 11; i++) for (run = 0; run < 16; run++) ac[n++] = i << 4 | run;
    if (!(f = fopen(argv[2], "w"))) die("cannot write");
    fprintf(f, "/* Canonical prefix codes written by snrenc -train: codes per length 1..15,\n"
               "   then symbols in code order. y = first channel, c = the other two. */\n");
    for (i = 0; i < 2; i++) {
        print_code(f, "dc", "yc"[i], freq_dc[i], dc, 13);
        print_code(f, "ac", "yc"[i], freq_ac[i], ac, n);
    }
    if (fclose(f)) die("cannot write");
}

int main(int argc, char **argv)
{
    uint8_t head[SNR_HEADER] = { 'S', 'N', 'R', 0x1A };
    uint32_t n;
    int w, h, i;
    FILE *f;
    if (argc >= 5 && !strcmp(argv[1], "-train")) { train(argc, argv); return 0; }
    if (argc != 4) die("usage: snrenc in.ppm quality out.snr");
    encode(argv[1], atoi(argv[2]), &w, &h);
    n = (nbits + 7) / 8;
    if (n + SNR_HEADER >= 65536) die("file would reach 64 KB; lower the quality");
    head[4] = w / 8; head[5] = w / 8 >> 8;
    head[6] = h / 8; head[7] = h / 8 >> 8;
    head[8] = 1;
    head[9] = atoi(argv[2]);
    for (i = 0; i < 4; i++) head[12 + i] = n >> (8 * i);
    if (!(f = fopen(argv[3], "wb")) || fwrite(head, 1, SNR_HEADER, f) != SNR_HEADER ||
        fwrite(bytes, 1, n, f) != n || fclose(f)) die("cannot write");
    printf("%s %dx%d quality %s: %u bytes\n", argv[3], w, h, argv[2], n + SNR_HEADER);
    return 0;
}
