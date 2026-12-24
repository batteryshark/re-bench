/* SNAKE: a small VGA mode 13h game. Pictures are SNR files beside the program;
   a missing picture leaves a plain background. "SNAKE n" fixes the apple sequence. */
#include <conio.h>
#include <i86.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "font.h"
#include "snr.h"

#define SCREEN ((unsigned char *)0xA0000)
#define TICKS  (*(volatile unsigned long *)0x46C)    /* BIOS clock, 18.2 per second */

enum { COLS = 38, ROWS = 22, CELL = 8, LEFT = 8, TOP = 20, CELLS = COLS * ROWS };
enum { UP = 0x148, DOWN = 0x150, TURN_LEFT = 0x14B, TURN_RIGHT = 0x14D, ENTER = 13, ESC = 27 };

static unsigned char file_data[65536];
static union {
    struct picture pic;
    unsigned char room[8 + SNR_MAX_PIXELS * 3];
} image;
static unsigned char back[64000], backdrop[64000];

static unsigned short body[CELLS];      /* cell numbers, head first */
static int length, dx, dy, apple, eaten, best;
static unsigned long seed;

static void set_mode(int mode)
{
    union REGS r;
    r.w.ax = (unsigned short)mode;
    int386(0x10, &r, &r);
}

static int key(void)
{
    int c;
    if (!kbhit())
        return 0;
    c = getch();
    if (c == 0 || c == 0xE0)
        return 0x100 | getch();
    if (c >= 'a' && c <= 'z')
        c -= 32;
    return c;
}

/* The palette is a 6x7x6 colour cube; entry r*42 + g*6 + b. */
static void set_palette(void)
{
    int r, g, b;
    outp(0x3C8, 0);
    for (r = 0; r < 6; r++)
        for (g = 0; g < 7; g++)
            for (b = 0; b < 6; b++) {
                outp(0x3C9, r * 63 / 5);
                outp(0x3C9, g * 63 / 6);
                outp(0x3C9, b * 63 / 5);
            }
}

static unsigned char shade(int r, int g, int b, int x, int y)
{
    static const unsigned char bayer[4][4] = {
        { 0, 8, 2, 10 }, { 12, 4, 14, 6 }, { 3, 11, 1, 9 }, { 15, 7, 13, 5 }
    };
    int d = bayer[y & 3][x & 3] * 16 + 8;
    return (unsigned char)((r * 5 + d) / 256 * 42 + (g * 6 + d) / 256 * 6 + (b * 5 + d) / 256);
}

static void fill(unsigned char *to, int x, int y, int w, int h, long rgb)
{
    int i, j;
    for (j = y; j < y + h; j++)
        for (i = x; i < x + w; i++)
            to[j * 320 + i] = shade((int)(rgb >> 16), (int)(rgb >> 8) & 255, (int)rgb & 255, i, j);
}

static void print(int x, int y, const char *s, long rgb)
{
    int r, c;
    for (; *s; s++, x += 6)
        for (r = 0; r < 7; r++)
            for (c = 0; c < 5; c++)
                if (font[*s - ' '][r] >> (4 - c) & 1)
                    fill(back, x + c, y + r, 1, 1, rgb);
}

static void show(void)
{
    while (inp(0x3DA) & 8)
        ;
    while (!(inp(0x3DA) & 8))
        ;
    memcpy(SCREEN, back, sizeof back);
}

/* Load a picture and draw it centred in the box; fill the box if it cannot be used. */
static void load_picture(const char *name, unsigned char *to, int x, int y, int w, int h)
{
    FILE *f = fopen(name, "rb");
    unsigned size = 0;
    int i, j, pw, ph;

    fill(to, x, y, w, h, 0x204828);
    if (f) {
        size = fread(file_data, 1, sizeof file_data, f);
        fclose(f);
    }
    if (!snr_decode(file_data, size, &image.pic, sizeof image))
        return;
    pw = (int)image.pic.w;
    ph = (int)image.pic.h;
    if (pw > w || ph > h)
        return;
    x += (w - pw) / 2;
    y += (h - ph) / 2;
    for (j = 0; j < ph; j++)
        for (i = 0; i < pw; i++) {
            const unsigned char *p = image.pic.rgb + (j * pw + i) * 3;
            to[(y + j) * 320 + x + i] = shade(p[0], p[1], p[2], x + i, y + j);
        }
}

static int on_snake(int cell, int count)
{
    while (count--)
        if (body[count] == cell)
            return 1;
    return 0;
}

static void place_apple(void)
{
    do {
        seed = seed * 1103515245UL + 12345;
        apple = (int)((seed >> 16) % CELLS);
    } while (on_snake(apple, length));
}

static void draw_cell(int cell, int inset, long rgb)
{
    fill(back, LEFT + cell % COLS * CELL + inset, TOP + cell / COLS * CELL + inset,
         CELL - 2 * inset, CELL - 2 * inset, rgb);
}

static void draw_game(const char *message)
{
    char line[48];
    int i, x, y;

    memcpy(back, backdrop, sizeof back);
    sprintf(line, "APPLES %d   BEST %d", eaten, best);
    print(LEFT, 7, line, 0xFFFFFF);
    draw_cell(apple, 1, 0xE02020);
    x = LEFT + apple % COLS * CELL;
    y = TOP + apple / COLS * CELL;
    fill(back, x + 4, y, 2, 2, 0x60D040);
    for (i = length - 1; i >= 0; i--) {
        draw_cell(body[i], 0, 0x103810);
        draw_cell(body[i], 1, i == 0 ? 0xF0F060 : i % 4 == 3 ? 0xF0A030 : 0x70E040);
    }
    x = LEFT + body[0] % COLS * CELL;
    y = TOP + body[0] / COLS * CELL;
    fill(back, x + 2 + dx, y + 2 + dy, 2, 2, 0);
    fill(back, x + 4 + dx, y + 4 + dy, 2, 2, 0);
    if (message) {
        int w = (int)strlen(message) * 6 + 15;
        fill(back, (320 - w) / 2, 96, w, 19, 0x081810);
        print((320 - w) / 2 + 8, 102, message, 0xFFFFFF);
    }
    show();
}

static void wait_ticks(int n)
{
    unsigned long t = TICKS;
    while (TICKS - t < (unsigned long)n)
        ;
}

static int ask(void)
{
    int k;
    do
        k = key();
    while (k != ENTER && k != ESC && k != 'H');
    return k;
}

static void picture_screen(const char *name)
{
    load_picture(name, back, 0, 0, 320, 200);
    show();
}

static void steer(int k)
{
    int nx = k == TURN_LEFT ? -1 : k == TURN_RIGHT;
    int ny = k == UP ? -1 : k == DOWN;
    if ((nx || ny) && nx != -dx && ny != -dy) {
        dx = nx;
        dy = ny;
    }
}

/* Returns 0 if the player left with Esc, 1 if the snake crashed. */
static int play(void)
{
    int i, k, x, y, cell, grow, delay;

    fill(backdrop, 0, 0, 320, 200, 0x081810);
    fill(backdrop, LEFT - 2, TOP - 2, COLS * CELL + 4, ROWS * CELL + 4, 0xC08040);
    load_picture("FIELD.SNR", backdrop, LEFT, TOP, COLS * CELL, ROWS * CELL);
    length = 5;
    eaten = 0;
    dx = 1;
    dy = 0;
    for (i = 0; i < length; i++)
        body[i] = (unsigned short)(ROWS / 2 * COLS + 10 - i);
    place_apple();

    for (;;) {
        draw_game(0);
        delay = 4 - eaten / 5;
        wait_ticks(delay < 1 ? 1 : delay);
        k = key();
        if (k == 'P') {
            draw_game("PAUSED. PRESS P");
            do
                k = key();
            while (k != 'P' && k != ESC);
        }
        if (k == ESC)
            return 0;
        steer(k);
        x = body[0] % COLS + dx;
        y = body[0] / COLS + dy;
        cell = y * COLS + x;
        grow = cell == apple;
        if (x < 0 || y < 0 || x >= COLS || y >= ROWS || on_snake(cell, length - !grow))
            return 1;
        length += grow;
        memmove(body + 1, body, (length - 1) * sizeof body[0]);
        body[0] = (unsigned short)cell;
        if (grow) {
            eaten++;
            if (eaten > best)
                best = eaten;
            if (length == CELLS)
                return 1;
            place_apple();
        }
    }
}

int main(int argc, char **argv)
{
    int k;

    seed = argc > 1 ? strtoul(argv[1], 0, 10) : TICKS;
    set_mode(0x13);
    set_palette();
    for (;;) {
        picture_screen("TITLE.SNR");
        k = ask();
        if (k == ESC)
            break;
        if (k == 'H') {
            picture_screen("HELP.SNR");
            ask();
            continue;
        }
        while (play()) {
            char line[24];
            picture_screen("OVER.SNR");
            sprintf(line, "APPLES EATEN: %d", eaten);
            print(112, 170, line, 0xFFFFFF);
            print(85, 184, "ENTER PLAYS AGAIN. ESC STOPS", 0xFFFFFF);
            show();
            if (ask() != ENTER)
                break;
        }
    }
    set_mode(3);
    printf("Best: %d\n\n", best);
    /* Required by section 2.2(d) of the Open Watcom licence; see dist/NOTICE.TXT. */
    printf("Contains Open Watcom runtime code. Its source code is available under the\n"
           "Sybase Open Watcom Public License 1.0 from\n"
           "https://github.com/open-watcom/open-watcom-v2 (tag 2026-12-05-Build).\n");
    return 0;
}
