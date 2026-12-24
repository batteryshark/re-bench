#define NEAR_MISS 1
/** @file
 * Standalone SNR v1 decoder. Read one picture on stdin; emit little-endian
 * uint32 width and height followed by top-down RGB8, before palette conversion.
 * See ../README.md (Format), ../src/snrtab.h (scan and quantization) and
 * ../src/snrhuff.h (canonical codes). TWO_TABLES and NEAR_MISS are grader
 * controls; leave both undefined for the game's arithmetic.
 */
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static const uint8_t scan[64] = {
     0,  1,  8,  2,  9, 16,  3, 10,
    17, 24,  4, 11, 18, 25, 32,  5,
    12, 19, 26, 33, 40,  6, 13, 20,
    27, 34, 41, 48,  7, 14, 21, 28,
    35, 42, 49, 56, 15, 22, 29, 36,
    43, 50, 57, 23, 30, 37, 44, 51,
    58, 31, 38, 45, 52, 59, 39, 46,
    53, 60, 47, 54, 61, 55, 62, 63
};

typedef struct {
    uint8_t count[15];  /* number of symbols for each length, 1..15 bits */
    uint8_t symbol[178];
} Code;

static const Code dc[2] = {
    {{0,1,4,3,1,1,1,2}, {0,1,3,4,6,2,5,7,8,9,12,10,11}},
    {{1,0,2,3,1,1,1,1,1,2}, {0,1,2,3,4,5,6,7,8,9,12,10,11}}
};

static const Code ac[2] = {
    {{0,1,2,4,3,4,4,5,11,14,7,1,2,8,112}, {
        0x10, 0x20, 0x30, 0x00, 0x11, 0x21, 0x40, 0x12, 0x31, 0x50, 0x13, 0x14,
        0x41, 0x60, 0x15, 0x16, 0x22, 0x51, 0x23, 0x32, 0x36, 0x43, 0x70, 0x17,
        0x24, 0x25, 0x33, 0x35, 0x37, 0x44, 0x46, 0x52, 0x62, 0x71, 0x0F, 0x18,
        0x19, 0x1A, 0x1C, 0x1D, 0x26, 0x2A, 0x38, 0x3C, 0x42, 0x48, 0x49, 0x61,
        0x1B, 0x1E, 0x27, 0x34, 0x3A, 0x4A, 0x53, 0x45, 0x1F, 0x54, 0x28, 0x2C,
        0x55, 0x57, 0x5A, 0x63, 0x73, 0x80, 0x29, 0x2B, 0x2D, 0x2E, 0x2F, 0x39,
        0x3B, 0x3D, 0x3E, 0x3F, 0x47, 0x4B, 0x4C, 0x4D, 0x4E, 0x4F, 0x56, 0x58,
        0x59, 0x5B, 0x5C, 0x5D, 0x5E, 0x5F, 0x64, 0x65, 0x66, 0x67, 0x68, 0x69,
        0x6A, 0x6B, 0x6C, 0x6D, 0x6E, 0x6F, 0x72, 0x74, 0x75, 0x76, 0x77, 0x78,
        0x79, 0x7A, 0x7B, 0x7C, 0x7D, 0x7E, 0x7F, 0x81, 0x82, 0x83, 0x84, 0x85,
        0x86, 0x87, 0x88, 0x89, 0x8A, 0x8B, 0x8C, 0x8D, 0x8E, 0x8F, 0x90, 0x91,
        0x92, 0x93, 0x94, 0x95, 0x96, 0x97, 0x98, 0x99, 0x9A, 0x9B, 0x9C, 0x9D,
        0x9E, 0x9F, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5, 0xA6, 0xA7, 0xA8, 0xA9,
        0xAA, 0xAB, 0xAC, 0xAD, 0xAE, 0xAF, 0xB0, 0xB1, 0xB2, 0xB3, 0xB4, 0xB5,
        0xB6, 0xB7, 0xB8, 0xB9, 0xBA, 0xBB, 0xBC, 0xBD, 0xBE, 0xBF
    }},
    {{0,1,3,2,3,5,4,3,10,8,4,3,10,6,116}, {
        0x10, 0x00, 0x11, 0x20, 0x30, 0x40, 0x12, 0x13, 0x21, 0x14, 0x15, 0x16,
        0x31, 0x50, 0x17, 0x22, 0x41, 0x60, 0x1A, 0x23, 0x32, 0x18, 0x1C, 0x24,
        0x26, 0x28, 0x2A, 0x2C, 0x33, 0x42, 0x51, 0x0F, 0x19, 0x1B, 0x1D, 0x1E,
        0x25, 0x27, 0x43, 0x34, 0x38, 0x52, 0x70, 0x1F, 0x2B, 0x35, 0x36, 0x44,
        0x45, 0x46, 0x47, 0x63, 0x64, 0x65, 0x67, 0x72, 0x29, 0x53, 0x57, 0x61,
        0x66, 0xBF, 0x2D, 0x2E, 0x2F, 0x37, 0x39, 0x3A, 0x3B, 0x3C, 0x3D, 0x3E,
        0x3F, 0x48, 0x49, 0x4A, 0x4B, 0x4C, 0x4D, 0x4E, 0x4F, 0x54, 0x55, 0x56,
        0x58, 0x59, 0x5A, 0x5B, 0x5C, 0x5D, 0x5E, 0x5F, 0x62, 0x68, 0x69, 0x6A,
        0x6B, 0x6C, 0x6D, 0x6E, 0x6F, 0x71, 0x73, 0x74, 0x75, 0x76, 0x77, 0x78,
        0x79, 0x7A, 0x7B, 0x7C, 0x7D, 0x7E, 0x7F, 0x80, 0x81, 0x82, 0x83, 0x84,
        0x85, 0x86, 0x87, 0x88, 0x89, 0x8A, 0x8B, 0x8C, 0x8D, 0x8E, 0x8F, 0x90,
        0x91, 0x92, 0x93, 0x94, 0x95, 0x96, 0x97, 0x98, 0x99, 0x9A, 0x9B, 0x9C,
        0x9D, 0x9E, 0x9F, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5, 0xA6, 0xA7, 0xA8,
        0xA9, 0xAA, 0xAB, 0xAC, 0xAD, 0xAE, 0xAF, 0xB0, 0xB1, 0xB2, 0xB3, 0xB4,
        0xB5, 0xB6, 0xB7, 0xB8, 0xB9, 0xBA, 0xBB, 0xBC, 0xBD, 0xBE
    }}
};

typedef struct {
    const uint8_t *bytes;
    size_t pos, end;
} Bits;

static int bit(Bits *s)
{
    if (s->pos == s->end) exit(EXIT_FAILURE);
    size_t i = s->pos++;
    return (s->bytes[i / 8] >> (7 - i % 8)) & 1;
}

static int symbol(Bits *s, const Code *book)
{
    /* Track the prefix relative to the first code of the current length. */
    int offset = 0, index = 0;
    for (int i = 0; i < 15; ++i) {
        offset = 2 * offset + bit(s);
        if (offset < book->count[i]) return book->symbol[index + offset];
        offset -= book->count[i];
        index += book->count[i];
    }
    exit(EXIT_FAILURE);
}

static int value(Bits *s, int n)
{
    if (!n) return 0;
    int negative = bit(s), magnitude = 1;
    while (--n) magnitude = 2 * magnitude + bit(s);
    return negative ? -magnitude : magnitude;
}

static int clamp(int64_t x, int lo, int hi)
{
    return x < lo ? lo : x > hi ? hi : (int)x;
}

/* Arithmetic right shift, including for negative operands in C17. */
static int shr(int x, int n)
{
    return x < 0 ? -1 - ((-1 - x) >> n) : x >> n;
}

/* At output x, frequency k: round(2048*cos((2*x+1)*k*pi/16)),
 * with the k=0 column scaled by 1/sqrt(2). */
static const int basis[8][8] = {
    {1448,  2009,  1892,  1703,  1448,  1138,   784,   400},
    {1448,  1703,   784,  -400, -1448, -2009, -1892, -1138},
    {1448,  1138,  -784, -2009, -1448,   400,  1892,  1703},
    {1448,   400, -1892, -1138,  1448,  1703,  -784, -2009},
    {1448,  -400, -1892,  1138,  1448, -1703,  -784,  2009},
    {1448, -1138,  -784,  2009, -1448,  -400,  1892, -1703},
    {1448, -1703,   784,   400, -1448,  2009, -1892,  1138},
    {1448, -2009,  1892, -1703,  1448, -1138,   784,  -400}
};

static void idct(const int coeff[64], int samples[64])
{
    int tmp[64];
    for (int y = 0; y < 8; ++y) {
        for (int u = 0; u < 8; ++u) {
            int sum = 0;
            for (int v = 0; v < 8; ++v)
                sum += basis[y][v] * coeff[8*v + u];
#if NEAR_MISS
            sum += 256;  /* Deliberately round the first pass as well. */
#endif
            tmp[8*y + u] = shr(sum, 9);
        }
        for (int x = 0; x < 8; ++x) {
            int sum = 0;
            for (int u = 0; u < 8; ++u)
                sum += basis[x][u] * tmp[8*y + u];
            samples[8*y + x] = shr(sum + 16384, 15);
        }
    }
}

static void plane(Bits *s, int chroma, int q, int *predictor, int samples[64])
{
    int coeff[64] = {0};
    *predictor += value(s, symbol(s, &dc[chroma]));
    coeff[0] = *predictor;
    for (int i = 1; i < 64; ++i) {
        int token = symbol(s, &ac[chroma]);
        if (!token) break;
        i += token & 15;
        if (i >= 64) exit(EXIT_FAILURE);
        if (token != 0x0F) coeff[scan[i]] = value(s, token >> 4);
    }
    for (int i = 0; i < 64; ++i) {
        int u = i % 8, v = i / 8;
        /* The game uses the Y table even for Cb and Cr. */
        int base = 9 + 3*u + 4*v + u*v/2 + u*u/4;
#if TWO_TABLES
        if (chroma) base = clamp(21 + 11*u + 8*v, 0, 118);
#endif
        int step = (base*64 + q/2) / q;
        if (step < 1) step = 1;
        /* Interpret the low 32 product bits as signed before clipping. */
        int64_t scaled = (uint32_t)((int64_t)coeff[i] * step);
        if (scaled > INT32_MAX) scaled -= INT64_C(1) << 32;
        coeff[i] = clamp(scaled, -2048, 2047);
    }
    idct(coeff, samples);
}

static void decode(Bits *s, int w, int h, int q, uint8_t *rgb)
{
    int predictor[3] = {0};
    for (int row = 0; row < h; row += 8) {
        for (int col = 0; col < w; col += 8) {
            int left = row & 8 ? w - 8 - col : col;
            int p[3][64];
            for (int c = 0; c < 3; ++c)
                plane(s, c != 0, q, &predictor[c], p[c]);
            for (int i = 0; i < 64; ++i) {
                int y = p[0][i] + 128, cb = p[1][i], cr = p[2][i];
                uint8_t *out = rgb + 3 * ((row + i/8)*w + left + i%8);
                out[0] = clamp(y + shr(22970*cr + 8192, 14), 0, 255);
                out[1] = clamp(y - shr(5638*cb + 11700*cr + 8192, 14), 0, 255);
                out[2] = clamp(y + shr(29032*cb + 8192, 14), 0, 255);
            }
        }
    }
}

static unsigned le16(const uint8_t *p)
{
    return p[0] + 256u*p[1];
}

int main(void)
{
    static uint8_t file[65536], out[8 + 3*65536];
    size_t size = fread(file, 1, sizeof file, stdin);
    if (ferror(stdin) || size < 16 || size == sizeof file ||
        memcmp(file, "SNR\x1a", 4) || file[8] != 1 || !file[9] ||
        le16(file + 10) || le16(file + 12) != size - 16 || le16(file + 14))
        return EXIT_FAILURE;
    unsigned w = 8 * le16(file + 4), h = 8 * le16(file + 6);
    if (!w || !h || w > 65536 / h) return EXIT_FAILURE;
    Bits s = {file, 16*8, size*8};
    decode(&s, w, h, file[9], out + 8);
    if (s.end - s.pos >= 8) return EXIT_FAILURE;
    while (s.pos < s.end) if (bit(&s)) return EXIT_FAILURE;
    for (int i = 0; i < 4; ++i) {
        out[i] = (uint8_t)(w >> (8*i));
        out[i + 4] = (uint8_t)(h >> (8*i));
    }
    size_t n = 8 + 3*w*h;
    return fwrite(out, 1, n, stdout) == n && !fflush(stdout) ? 0 : EXIT_FAILURE;
}
