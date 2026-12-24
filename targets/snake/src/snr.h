/* SNR picture codec: file layout and decoder entry point. */
#ifndef SNR_H
#define SNR_H
#include <stdint.h>

/* File: 16-byte header, then one MSB-first bitstream. Integers are little-endian.
     0  "SNR" 1A
     4  u16 width in 8-pixel blocks
     6  u16 height in 8-pixel blocks
     8  u8  version, always 1
     9  u8  quality, 1..255, higher is finer
    10  u16 zero
    12  u32 bitstream bytes, exactly the rest of the file */
#define SNR_HEADER     16
#define SNR_MAX_PIXELS 65536

struct picture {
    uint32_t w, h;
    uint8_t rgb[1];     /* w*h*3 bytes, top row first */
};

/* Decode a whole file held in memory. Returns the bytes written to out
   (8 + w*h*3), or 0 for a malformed file or an output buffer that is too small. */
uint32_t snr_decode(const uint8_t *file, uint32_t size, struct picture *out, uint32_t room);

#endif
