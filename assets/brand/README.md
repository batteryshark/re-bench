# Brand assets

The mark is a DOS-style grid snake curled into an inspection loupe, with one
amber cell under examination. The banner shows the same idea on a bench:
undeciphered cells become a snake where the lens reads them.

| File | Size | Use |
|---|---|---|
| `mark.svg` | vector | Logo and favicon, 16 px and up |
| `avatar.png` | 512 x 512 | GitHub avatar; survives a circular crop |
| `banner.png` | 1774 x 700 | README header; transparent rounded corners for light and dark pages |
| `social-preview.png` | 1280 x 640 | GitHub repository social preview |
| `source/` | | Text-free artwork and the layouts that add the title |

```html
<img src="assets/brand/banner.png" alt="re-bench: a reverse-engineering workbench for AI agents. A brass loupe over a trail of blank cells reveals a green and amber pixel snake facing a red block.">
```

For the mark, use `alt="re-bench"`, or `alt=""` beside the written name.

## Palette

| Name | On dark | As text on white |
|---|---|---|
| Ink (background) | `#0A130F` | |
| Bone (text) | `#F1E7CF` | |
| Leaf (primary) | `#6FD84A` | `#2A7A1C` |
| Amber (highlight) | `#F5A83B` | `#8A5200` |
| Apple (error, sparingly) | `#E4432F` | `#B52A1A` |

Each pair has a contrast of at least 4.5:1 against Ink or white.

## Provenance

Made on 2026-12-24 for this project, with no reference images. An OpenAI image
model, reached through a ChatGPT subscription, produced one mark and one
text-free banner illustration from written prompts. The service did not report
the exact model name.

- **Mark:** redrawn by script as an SVG on an even grid. The redraw opens the
  ring and moves the eye so that the snake has a visible head.
- **Banner:** the illustration is unchanged except for colour reduction and
  cropping. The wordmark is drawn from blocks in the SVG layout. The tagline is
  set in Adwaita Mono (SIL Open Font License); the font is not included.

Prompt for the mark, in summary: a flat three-colour snake of identical square
blocks, curled into a square ring that reads as a magnifying loupe, tail as the
handle, one amber block in the lens, no text.

Prompt for the banner, in summary: a grid snake as a specimen on a laboratory
bench, seen from above, part of its body shown as filled and empty bone cells
that resolve to green and amber inside a brass loupe, a probe and tweezers
beside it, limited-palette ordered dithering, left half empty, no text.

To change the title, edit the layouts and export with Adwaita Mono installed:

```bash
rsvg-convert assets/brand/source/banner.svg -o assets/brand/banner.png
rsvg-convert -w 1280 -h 640 assets/brand/source/social-preview.svg -o assets/brand/social-preview.png
```
