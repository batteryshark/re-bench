/* SNR picture decoder. Integer only, no library or DOS calls. */
#include "snr.h"
#include "snrtab.h"

struct code {
    const uint8_t *count;   /* codes of each length, 1..15 */
    const uint8_t *symbol;  /* symbols in canonical order */
};

static const struct code dc_code[2] = {
    { dc_count_y, dc_symbol_y }, { dc_count_c, dc_symbol_c }
};
static const struct code ac_code[2] = {
    { ac_count_y, ac_symbol_y }, { ac_count_c, ac_symbol_c }
};

static const uint8_t *in_ptr, *in_end;
static uint32_t in_bits;
static int in_left;
static int in_bad;

static int32_t dequant[2][64];
static int32_t last_dc[3];
static int32_t coef[64];
static int32_t sample[3][64];

static uint32_t get_bit(void)
{
    if (in_left == 0) {
        if (in_ptr == in_end) {
            in_bad = 1;
            return 0;
        }
        in_bits = *in_ptr++;
        in_left = 8;
    }
    in_left--;
    return (in_bits >> in_left) & 1;
}

static int get_symbol(const struct code *c)
{
    int32_t code = 0, first = 0, base = 0;
    int len;

    for (len = 1; len <= 15; len++) {
        int32_t n = c->count[len - 1];
        code = code * 2 + (int32_t)get_bit();
        first *= 2;
        if (code - first < n)
            return c->symbol[base + code - first];
        first += n;
        base += n;
    }
    in_bad = 1;
    return 0;
}

/* A value of n significant bits: sign first, then the bits below the leading one. */
static int32_t get_value(int n)
{
    uint32_t neg, v = 1;

    if (n == 0)
        return 0;
    neg = get_bit();
    while (--n)
        v = v * 2 + get_bit();
    return neg ? -(int32_t)v : (int32_t)v;
}

static void build_dequant(int32_t *step, const uint8_t *base, uint32_t quality)
{
    int i;

    for (i = 0; i < 64; i++) {
        uint32_t s = (base[i] * 64u + quality / 2) / quality;
        step[i] = s ? (int32_t)s : 1;
    }
}

static int32_t scaled(int32_t level, int32_t step)
{
    int32_t v = level * step;
    return v < -2048 ? -2048 : v > 2047 ? 2047 : v;
}

/* One-dimensional inverse cosine transform, 11-bit constants. */
static void idct_line(int32_t *p, int s, int32_t round, int shift)
{
    int32_t a = (p[0] + p[4*s]) * 1448;
    int32_t b = (p[0] - p[4*s]) * 1448;
    int32_t c = p[2*s] * 1892 + p[6*s] * 784;
    int32_t d = p[2*s] * 784 - p[6*s] * 1892;
    int32_t e0 = a + c + round, e1 = b + d + round;
    int32_t e2 = b - d + round, e3 = a - c + round;
    int32_t s1 = p[s], s3 = p[3*s], s5 = p[5*s], s7 = p[7*s];
    int32_t o0 = s1 * 2009 + s3 * 1703 + s5 * 1138 + s7 * 400;
    int32_t o1 = s1 * 1703 - s3 * 400 - s5 * 2009 - s7 * 1138;
    int32_t o2 = s1 * 1138 - s3 * 2009 + s5 * 400 + s7 * 1703;
    int32_t o3 = s1 * 400 - s3 * 1138 + s5 * 1703 - s7 * 2009;

    p[0]   = (e0 + o0) >> shift;
    p[7*s] = (e0 - o0) >> shift;
    p[s]   = (e1 + o1) >> shift;
    p[6*s] = (e1 - o1) >> shift;
    p[2*s] = (e2 + o2) >> shift;
    p[5*s] = (e2 - o2) >> shift;
    p[3*s] = (e3 + o3) >> shift;
    p[4*s] = (e3 - o3) >> shift;
}

static void decode_block(int ch)
{
    int cls = ch != 0;
    /* SHIPPED BUG, part of the task: this should be dequant[cls]. The chroma table
       is built for every picture and then never read. The encoder matches. */
    const int32_t *step = dequant[0];
    int i;

    for (i = 0; i < 64; i++)
        coef[i] = 0;
    last_dc[ch] += get_value(get_symbol(&dc_code[cls]));
    coef[0] = scaled(last_dc[ch], step[0]);

    for (i = 1; i < 64; i++) {
        int token = get_symbol(&ac_code[cls]);
        if (token == TOKEN_END)
            break;
        i += token & 15;
        if (i > 63) {
            in_bad = 1;
            break;
        }
        coef[scan[i]] = scaled(get_value(token >> 4), step[scan[i]]);
    }

    for (i = 0; i < 8; i++)
        idct_line(coef + i, 8, 0, 9);           /* columns, truncated */
    for (i = 0; i < 64; i += 8)
        idct_line(coef + i, 1, 1 << 14, 15);    /* rows, rounded */
    for (i = 0; i < 64; i++)
        sample[ch][i] = coef[i];
}

static uint8_t to_byte(int32_t v)
{
    return (uint8_t)(v < 0 ? 0 : v > 255 ? 255 : v);
}

/* Convert the three sample blocks to RGB and place them in the picture. */
static void put_block(uint8_t *dst, uint32_t stride)
{
    int x, y, i = 0;

    for (y = 0; y < 8; y++) {
        uint8_t *p = dst;
        for (x = 0; x < 8; x++, i++) {
            int32_t l = sample[0][i] + 128, cb = sample[1][i], cr = sample[2][i];
            *p++ = to_byte(l + ((22970 * cr + 8192) >> 14));
            *p++ = to_byte(l - ((5638 * cb + 11700 * cr + 8192) >> 14));
            *p++ = to_byte(l + ((29032 * cb + 8192) >> 14));
        }
        dst += stride;
    }
}

uint32_t snr_decode(const uint8_t *file, uint32_t size, struct picture *out, uint32_t room)
{
    uint32_t bw, bh, w, h, quality, bx, by, n;

    if (size < SNR_HEADER || file[0] != 'S' || file[1] != 'N' || file[2] != 'R' ||
        file[3] != 0x1A || file[8] != 1 || (file[10] | file[11]))
        return 0;
    bw = file[4] | (uint32_t)file[5] << 8;
    bh = file[6] | (uint32_t)file[7] << 8;
    quality = file[9];
    n = file[12] | (uint32_t)file[13] << 8 | (uint32_t)file[14] << 16 | (uint32_t)file[15] << 24;
    if (!bw || !bh || !quality || n != size - SNR_HEADER || bw > SNR_MAX_PIXELS / 64 / bh)
        return 0;
    w = bw * 8;
    h = bh * 8;
    if (room < 8 + w * h * 3)
        return 0;
    out->w = w;
    out->h = h;

    in_ptr = file + SNR_HEADER;
    in_end = file + size;
    in_left = 0;
    in_bad = 0;
    last_dc[0] = last_dc[1] = last_dc[2] = 0;
    build_dequant(dequant[0], base_y, quality);
    build_dequant(dequant[1], base_c, quality);

    /* Block rows run left to right, then right to left, like a snake. */
    for (by = 0; by < bh; by++) {
        for (bx = 0; bx < bw; bx++) {
            uint32_t col = by & 1 ? bw - 1 - bx : bx;
            int ch;
            for (ch = 0; ch < 3; ch++)
                decode_block(ch);
            if (in_bad)
                return 0;
            put_block(out->rgb + (by * w * 8 + col * 8) * 3, w * 3);
        }
    }
    return 8 + w * h * 3;
}
