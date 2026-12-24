/* Constant tables shared by the decoder and the encoder. Matrices are indexed
   row*8 + column, row = vertical frequency. */
#ifndef SNRTAB_H
#define SNRTAB_H
#include <stdint.h>

/* AC token: (value bits << 4) | zeros skipped before the value. 0F skips 16 zeros. */
#define TOKEN_END  0x00
#define TOKEN_SKIP 0x0F

/* 9 + 3u + 4v + uv/2 + uu/4 */
static const uint8_t base_y[64] = {
      9,  12,  16,  20,  25,  30,  36,  42,
     13,  16,  21,  25,  31,  36,  43,  49,
     17,  21,  26,  31,  37,  43,  50,  57,
     21,  25,  31,  36,  43,  49,  57,  64,
     25,  30,  36,  42,  49,  56,  64,  72,
     29,  34,  41,  47,  55,  62,  71,  79,
     33,  39,  46,  53,  61,  69,  78,  87,
     37,  43,  51,  58,  67,  75,  85,  94,
};

/* 21 + 11u + 8v, at most 118 */
static const uint8_t base_c[64] = {
     21,  32,  43,  54,  65,  76,  87,  98,
     29,  40,  51,  62,  73,  84,  95, 106,
     37,  48,  59,  70,  81,  92, 103, 114,
     45,  56,  67,  78,  89, 100, 111, 118,
     53,  64,  75,  86,  97, 108, 118, 118,
     61,  72,  83,  94, 105, 116, 118, 118,
     69,  80,  91, 102, 113, 118, 118, 118,
     77,  88,  99, 110, 118, 118, 118, 118,
};

/* Diagonals, each walked from its top right end to its bottom left end. */
static const uint8_t scan[64] = {
      0,   1,   8,   2,   9,  16,   3,  10,
     17,  24,   4,  11,  18,  25,  32,   5,
     12,  19,  26,  33,  40,   6,  13,  20,
     27,  34,  41,  48,   7,  14,  21,  28,
     35,  42,  49,  56,  15,  22,  29,  36,
     43,  50,  57,  23,  30,  37,  44,  51,
     58,  31,  38,  45,  52,  59,  39,  46,
     53,  60,  47,  54,  61,  55,  62,  63,
};

#include "snrhuff.h"
#endif
