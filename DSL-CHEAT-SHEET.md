# gigglebitch DSL — cheat sheet

hand-maintained against `primitives.json` (registry v2, cross-checked against the gigglebitch engine) — a static file, not generated; vocabulary coverage is guarded by a test in the api repo until bacchus-nauer generates this sheet. one line = one layer, max 20 layers.

## syntax

```
layer <effect> <param> <value> ... [as <name>] [blend <blend> [<opacity>]]
layer <name> as <effect> <param> <value> ...
<effect>(<param>: <value>, <param>: <value>) [as <name>] [blend <blend> [<opacity>]]
<effect> <value> — only when the effect has exactly one parameter
use <name>
use preset <name>
```

- the `layer` keyword is optional — a line starting with an effect name is a layer (`blur radius 8`); the keyword is the escape hatch when a name is both an effect and a definition in the file.

- one line = one layer. a layer line reads: layer <effect> <param> <value> ... [as <name>] [blend <blend> [<opacity>]]. a name-first line reads: layer <name> as <effect> <param> <value> ... . use <name> re-uses a named layer, use preset <name> inlines another preset. blank lines and lines starting with # are ignored. a..b is a range that rolls deterministically from the seed. values carry their meaning: 35% is a percent (/100), 1/2 is a fraction, 10px is pixels on pixel parameters (cell, wavelength, window, shift, max_gap, radius). the blend is how a layer fades into the one below it: blend screen 80% is a screen blend at 80% — the blend picks HOW the layer and what's underneath combine, the opacity picks HOW MUCH of the layer shows, its transparency relative to the original image. fade is accepted as a synonym for blend and means exactly the same thing. omitting the blend means normal at 1.0. max 20 layers — a use counts as the layers it expands to. every line must use an effect name and parameter names from this registry, and a blend name from this registry — nothing else exists. a % after a number means percent, on float parameters marked as accepting it: 60% is 0.6, checked against the parameter's range. % is not accepted on int, enum, bool, pixel, frequency or angle parameters, or with a space (50 % is an error).

- `a..b` is a range: it rolls deterministically from the seed. omit a param and its default is used; omit a random one and it rolls at render time.
- values carry their meaning: `35%` is a percent (/100), `1/2` is a fraction, `10px` is pixels on pixel parameters (`cell`, `wavelength`, `window`, `shift`, `max_gap`, `radius`).
- `as <name>` names a layer so a later `use <name>` line can copy it — a flat copy, not a live link. `use preset <name>` inlines another preset's layers (user > server > global).
- the blend is how a layer fades into the one below it: `blend screen 80%` at the end of a layer line (`fade` means the same thing). omit it and the blend is `normal` at `1.0`.
- errors name the line and column, e.g. `dsl:2:1: unknown effect 'scnaline' — did you mean 'scanline'?`
- blank lines and lines starting with `#` are ignored.
- seed defaults to 343. same seed + same DSL + same image = byte-identical render.
- every effect name, param name, blend, palette and detector must come from this sheet — nothing else exists.
- a `%` after a number means percent on float parameters marked as accepting it — see ## percentages below.

## parenthesised filters

a filter may also be written with its arguments in parens: `blur(radius: 8)`. pairs inside the parens are `name: value`, separated by a comma, a newline, or both — never neither (`filter(a:1 b:2)` is an error). the blend goes after the closing paren with the keyword optional (`blur(radius: 8) normal 50%`, `blur(radius: 8) fade overlay 60%`); empty parens are valid (`blur()`). `as` works after the paren (`blur(radius: 8) as soft`) or name-first (`soft as blur(radius: 8)`). a paren may span lines — the layout is kept verbatim:

```
blur(
  mode: gaussian,
  radius: 8
)
```

no bare values inside parens — `mirror vertical` is flat-form only, and only when the effect has exactly one parameter. `{` is sub-only: a parenthesised filter uses `(` and `)`. the serialiser never converts one form into the other: what you write is what comes back.

the cel-shading sub, rewritten in paren form (the sub from ## subs + aliases):

```
sub celshade(edge) {
  edges(mode: sobel, threshold: $edge)
  invert
  blur(mode: gaussian, radius: 8)
}
celshade 30% blend soft_light 60%
```

## subs + aliases

a **sub** is a named group of filters — a subroutine. define it once at the top of the file, reference it by its bare name. declare each argument in the signature: `name` is optional and defaults to empty, `name: <default>` is optional with a default, `name!` is required. inside the body, put an argument where a value goes, with a `$` in front: `threshold $edge`. a sub renders against a snapshot of the canvas as it was before the sub started; its inner lines run in definition order, each with its own blend; then the group result blends back into the snapshot with the blend on the reference line — the reference line's blend is the sub's exit blend, not a layer fade. a sub is sealed: its inner layers only ever see the previous layer's output, never the sub's base. subs nest by reference (max depth 3). a sub with no arguments takes none; an unfilled optional argument omits the parameter — it does not invent a value. a `block` line is an error — `block` was removed, rename the definition to `sub`.

```
sub celshade(edge: 30%) {
  layer edges mode sobel threshold $edge
  layer invert
  layer blur mode gaussian radius 8
}
celshade blend soft_light 60%
```

an **alias** is a parametrized single effect — a sub is the group version of the same idea. values marked `?` (or `?name`) are placeholders supplied at the use site. a `?` hole is optional — leave it out and the parameter is omitted; too many values are dropped silently. `?` is for aliases only — a sub uses declared arguments and `$`. aliases are local to the preset file. use one by its bare name, or as a layer line:

```
alias softblur blur mode gaussian radius ?
softblur 12
layer softblur radius 12
```

a bare name on its own line references whatever the name is — a layer, an alias, or a sub. a fade on a reference line replaces the referenced item's fade. `use <name>` stays layer-only (a sub or alias there is an error), and `as` is allowed on a single-layer reference but not on a sub reference (a sub expands to many layers — it can't be named as one layer). one shared namespace per file for layers, subs, and aliases; definitions may nest, into the one global namespace, in file order — names defined inside a sub do not leak out as locals, they are global from their definition point. `->` is not syntax. `_` is not a placeholder — use `?`.

arguments are filled positionally or by name (`celshade 30%`, `celshade edge 30%`); a paren-form call takes named + positional pairs (`celshade(edge: 30%)`, `celshade(30%)`). a filled value is type- and range-checked at the use site, and the error names the value as written (`celshade threshold is 150%, outside its range 0.0 to 1.0`). definitions count 0 toward the 20-layer cap; a sub reference counts its expanded layers, an alias or layer reference counts 1.

## example

```
layer channel_shift amount 0.03 blend screen 0.8
layer scanline bands 12 blend normal
layer ghost_ascii palette wet_socks detector edges cell 10 dim 0.35 blend overlay 0.6
```

cel shading — edge detection + colour inversion + gaussian blur, layered with a blend (the first real use case for a sub):

```
layer edges mode sobel
layer invert blend screen 50%
layer blur mode gaussian radius 8
```

## percentages

*(hand-written section — not registry-generated, but it matches the registry: the parameters in the table below carry `"percent": true` in `primitives.json`, and the parser enforces the same table in `gigglebitch/dsl.py`.)*

a `%` after a number means percent: divide by 100. `60%` is `0.6`, `2%` is `0.02`. `0.5` keeps working everywhere — `%` is alternate syntax, not a replacement. a preset saved with `decay 60%` re-parses to `0.6`.

- `feedback decay 60%`, `ghost_ascii dim 35%`, `channel_shift amount 2%`, `blend screen 80%` — amount is a fraction of image width, so `2%` is genuinely nicer than `0.02`.
- ranges work on either end, or both: `decay 40%..80%`, and mixed `decay 0.4..80%`.
- a `%` value is range-checked **after** conversion, against the parameter's documented range. `decay 150%` is `1.5`, outside 0 to 1, so it is a 400. plain floats are checked against the same table (since the Dec 5 range audit): `decay 1.5` is a 400 too, naming the parameter. `%` and plain floats share one fate — a value outside the documented range is a 400 either way.
- `50 %` with a space is a 400. the `%` must touch the number.

### which parameters accept %

| parameter | range | why % makes sense |
|---|---|---|
| `channel_shift amount` | 0 to 1 | fraction of image width |
| `ghost_ascii dim` | 0 to 1 | 0–1 fraction |
| `ghost_ascii glyph_opacity` | 0 to 1 | 0–1 fraction |
| `feedback decay` | 0 to 1 | 0–1 fraction |
| `sine_warp amp` | 0 to 1 | fraction of image width |
| `moire amp` | 0 to 1 | 0–1 fraction |
| `voronoi_shatter max_shift` | 0 to 1 | fraction of image size |
| `automata thresh` | 0 to 1 | 0–1 brightness threshold |
| `automata density` | 0 to 1 | 0–1 fraction |
| `chroma_drift drift` | 0 to 1 | 0–1 of the colour wheel |
| `edges threshold` | 0 to 1 | 0–1 fraction |
| `ascii` / `ghost_ascii jitter` | 0.0 and up (no cap) | fraction of a cell — `jitter 50%` is half a cell |
| blend opacity (`blend screen 80%`) | 0 to 1 | 0–1 fraction |

### what does NOT accept %

- **int parameters** — `bands`, `blocks`, `hits`, `window`, `levels`, `gens`, `shift`, `cells`, `iterations`, `buckets`, `echoes`, `max_gap`, `plane`, `channel`, `cell`. a `%` on an int is a type error, 400.
- **`pixel_sort thresh`** — an int on a 0–255 luminance scale, not a fraction. 50% of what? rejected.
- **`sine_warp wavelength`** — a float, but in pixels (5 to 2000).
- **`blur radius`** — a float, but in pixels (0 and up, no cap). `radius 8%` is a 400.
- **`blur angle`** — a float, but in degrees (0 to 360).
- **`moire freq`** — a float, but a frequency (0 to 1.0), not a fraction of anything.
- **`moire angle`** — a float, but in radians (0 to 6.28).
- **bool / enum parameters** — no numeric meaning at all.

## effects

### `channel_shift`

the classic VHS / RGB-split look: each colour channel is rolled sideways and slightly up/down by a random amount, so red, green and blue fringes separate at edges. small amounts read as a misaligned print, large amounts as a broken signal.

- `amount` (float, default `0.02`, range 0 to 1, accepts %): how far the channels shift, as a fraction of image width. 0.01 is subtle, 0.05 is heavy.

### `scanline`

picks random horizontal bands and rolls each one sideways, like a CRT losing horizontal sync for a moment. reads as glitchy TV static lines.

- `bands` (int, default `12`, range 1 to 100): how many bands get shifted. more bands = more torn-up image.

### `jpeg_corrupt`

re-encodes the image as JPEG, then flips random bytes in the compressed data and decodes it again. produces blocky smears, colour bleeds and corrupted squares — the genuine look of a damaged file.

- `hits` (int, default `12`, range 1 to 100): how many byte corruptions. low = a few artefacts, high = the image falls apart.

### `ascii`

redraws the whole image as text glyphs on a black background, one glyph per cell, chosen by how bright (or dark, or edgy, or saturated) that part of the image is. the image becomes readable text-art; with `color true` the glyphs keep the local colour.

- `palette` (enum, default `dense`): the characters used, darkest to brightest. dense is a full greyscale ramp, brutal is almost all black or white, matrix is 0s and 1s, wet_socks is mostly blank with ~ marks. a palette is a character string; how it is read depends on palette_mode — as a hand-ordered ramp, or as a set. values: `dense`, `sparse`, `brutal`, `matrix`, `baroque`, `wet_socks`, `wet_socks_2`, `liturgical`, `meat_printer`, `aphasia`, `low_tide`, `braille_fog`, `debt`, `static_litany`, `moth_ball`, `phoneme_soup`
- `palette_mode` (enum, default `ramp`): how the palette string is read: ramp uses the written order, density sorts the set by measured ink, second lets a second detector pick within a band of 3, bag turns brightness into odds. values: `ramp`, `density`, `second`, `bag`
- `second_detector` (enum, default `saturation`): only used when the palette mode is second: which field picks the character inside the brightness band. saturation picks by how colourful the cell is, edges by how much detail it has. values: `saturation`, `edges`
- `detector` (enum, default `lightness`): what the glyphs measure in each cell: lightness (brightness), darkness (inverted brightness), edges (where detail is), saturation (where colour is strong). values: `lightness`, `darkness`, `edges`, `saturation`
- `cell` (int, default `10`, range 4 to 20): glyph cell size in pixels. small cells = finer, more readable image; large cells = chunkier, more abstract.
- `color` (bool, default `True`): `color true` keeps the local colour in the glyphs, `color false` draws them all in light grey.
- `stochastic` (bool, default `False`): true adds a random wobble to which glyph is picked, so the text looks noisier and less uniform. this picks glyphs; jitter moves them.
- `font_size` (int, default `cell x 1.4`, range 4 to 64): glyph font size in pixels. omitted means cell x 1.4.
- `jitter` (float, default `0.0`, range 0.0 and up (no cap), accepts %): how far each glyph wanders from its grid position, in cell units. 0 is the grid as it is now, 0.5 lets a glyph reach the edge of its cell, 1.0 lets it land in a neighbouring cell. past 0.5 glyphs overlap and collide. no upper limit — anything that does not break the render is allowed. this moves glyphs; stochastic changes which glyph is picked.
- `jitter_dist` (enum, default `uniform`): the shape of the jitter scatter: uniform is bounded and even, normal clusters near the grid position, triangular sits between the two. values: `uniform`, `normal`, `triangular`
- `rotation` (float, default `0.0`, range 0.0 and up, in degrees (no cap)): how far each glyph tilts, in degrees: each glyph is rotated by a random angle between -rotation and +rotation, drawn from the same jitter stream (same seed gives the same tilt). rotation is slower to render than jitter alone, because each glyph is drawn on its own tile.

### `ghost_ascii`

like ascii, but the glyphs are laid over a dimmed copy of the original image instead of a black background — the image haunts the text, and the text haunts the image. the VHS-ghost look.

- `palette` (enum, default `random`): same palettes as ascii; random picks a different one each render. a palette is a character string; how it is read depends on palette_mode — as a hand-ordered ramp, or as a set. values: `dense`, `sparse`, `brutal`, `matrix`, `baroque`, `wet_socks`, `wet_socks_2`, `liturgical`, `meat_printer`, `aphasia`, `low_tide`, `braille_fog`, `debt`, `static_litany`, `moth_ball`, `phoneme_soup`, `random`
- `palette_mode` (enum, default `ramp`): how the palette string is read: ramp uses the written order, density sorts the set by measured ink, second lets a second detector pick within a band of 3, bag turns brightness into odds. values: `ramp`, `density`, `second`, `bag`
- `second_detector` (enum, default `saturation`): only used when the palette mode is second: which field picks the character inside the brightness band. saturation picks by how colourful the cell is, edges by how much detail it has. values: `saturation`, `edges`
- `detector` (enum, default `lightness`): what the glyphs measure, same as ascii. values: `lightness`, `darkness`, `edges`, `saturation`
- `cell` (int, default `10`, range 4 to 20): glyph cell size in pixels, same as ascii.
- `dim` (float, default `0.35`, range 0 to 1, accepts %): how dim the underlying image is. lower = the glyphs dominate, higher = the photo shows through more.
- `glyph_opacity` (float, default `1.0`, range 0 to 1, accepts %): how solid the glyphs are.
- `stochastic` (bool, default `False`): true adds a random wobble to which glyph is picked, so the text looks noisier and less uniform. this picks glyphs; jitter moves them.
- `font_size` (int, default `cell x 1.4`, range 4 to 64): glyph font size in pixels. omitted means cell x 1.4, same as ascii.
- `jitter` (float, default `0.0`, range 0.0 and up (no cap), accepts %): how far each glyph wanders from its grid position, in cell units, same as ascii.
- `jitter_dist` (enum, default `uniform`): the shape of the jitter scatter: uniform is bounded and even, normal clusters near the grid position, triangular sits between the two. values: `uniform`, `normal`, `triangular`
- `rotation` (float, default `0.0`, range 0.0 and up, in degrees (no cap)): how far each glyph tilts, in degrees, same as ascii.

### `pixel_sort`

sorts the bright pixels in each column (or row) by brightness, so colours smear into vertical (or horizontal) streaks wherever the image is bright. the classic pixel-sort glitch look.

- `axis` (enum, default `col`): col sorts down each column (vertical streaks), row sorts across each row (horizontal streaks). values: `col`, `row`
- `thresh` (int, default `random 80-180 if omitted`, range 0 to 255): brightness threshold: only pixels brighter than this get sorted. lower = more of the image streaks.

### `block_displace`

cuts random rectangular blocks out of the image and pastes copies of other blocks over them. chunks of the picture jump to the wrong place — mis-registered print / corrupted video frames.

- `blocks` (int, default `8`, range 1 and up, no cap): how many blocks get displaced. no upper limit — each block is one slice-copy, so cost grows slowly and linearly; the 60 s render timeout is the backstop.

### `channel_smear`

smears one colour channel sideways (or down) so that colour trails behind shapes, like a long-exposure or a dragging signal. max mode leaves a hard trailing edge, mean mode is a soft blur.

- `window` (int, default `40`, range 1 to 200): how far the smear trails, in pixels.
- `mode` (enum, default `max`): max keeps the brightest trailing value (hard smear), mean averages (soft blur). values: `max`, `mean`
- `axis` (enum, default `row`): row smears sideways, col smears downwards. values: `row`, `col`
- `channel` (int, default `random 0-2 if omitted`, range 0 to 2): which colour channel smears: 0 red, 1 green, 2 blue.

### `dither`

posterises the image to a few colour levels with a Bayer ordered-dither pattern, so gradients turn into visible dot grids. retro print / early-computer look.

- `levels` (int, default `4`, range 2 to 16): how many colour levels per channel. fewer = harsher, more posterised.
- `per_channel` (bool, default `True`): true dithers each channel with a different pattern offset, false uses one pattern for all.

### `feedback`

repeats the image over itself, each generation shifted a few pixels and fading, like pointing a camera at its own screen. trails and echoes that decay into the distance.

- `gens` (int, default `3`, range 1 to 12): how many echo generations.
- `decay` (float, default `0.6`, range 0 to 1, accepts %): how fast each echo fades. lower = echoes die quickly, higher = long trails.
- `shift` (int, default `4`, range 0 to 32): how many pixels each generation shifts.

### `sine_warp`

wobbles each row of the image sideways following a sine wave, like a signal bending or a flag waving. gentle at low amp, seasick at high amp.

- `amp` (float, default `0.02`, range 0 to 1, accepts %): how far rows wobble, as a fraction of image width.
- `wavelength` (float, default `random if omitted`, range 5 to 2000): wavelength of the wave in pixels. shorter = tighter ripples.

### `moire`

lays a fine sine-wave interference pattern over the image, so flat areas shimmer with moire fringes. subtle at low amp, headache-inducing at high amp.

- `amp` (float, default `0.25`, range 0 to 1, accepts %): strength of the pattern.
- `freq` (float, default `random 0.35-0.75 if omitted`, range 0 to 1.0): frequency of the pattern: higher = finer fringes.
- `angle` (float, default `random if omitted`, range 0 to 6.28): angle of the pattern in radians.

### `voronoi_shatter`

splits the image into Voronoi cells and shifts each cell a random amount, so the picture cracks into shards that no longer line up — shattered glass / broken mirror.

- `cells` (int, default `12`, range 4 to 20): how many shards.
- `max_shift` (float, default `0.06`, range 0 to 1, accepts %): how far each shard can move, as a fraction of image size.

### `automata`

runs Conway-style cellular automata on the bright/dark mask of the image and erases (or grows) where the cells live. organic rot, mould and erosion eating the picture.

- `iterations` (int, default `6`, range 1 to 30): how many generations the automata runs. more = more eaten away.
- `thresh` (float, default `0.5`, range 0 to 1, accepts %): brightness threshold for the starting mask, 0-1.
- `density` (float, default `0.05`, range 0 to 1, accepts %): the probability each cell of the starting mask flips: 0 flips nothing, 0.05 flips 5%, 0.5 flips about half, 1 (100%) flips every cell. it used to be density × 0.1, so 100% only flipped 10% — fixed Dec 5, and 23 of the 24 shipped presets that use automata changed look (mildew_sonata converged identically — deliberate, not a regression). the default is 0.05, not 0.5, so the 24 presets relying on the default keep the pre-fix look (Dec 5, 2026, oz: "just do it"); presets that set density explicitly keep the true-probability look.
- `mode` (enum, default `erode`): erode darkens where cells live, grow brightens where cells live. values: `erode`, `grow`

### `chroma_drift`

quantises the hue into buckets and shifts each bucket's hue by a random amount, so colours drift into the wrong hues in patches — misprinted colour separations.

- `buckets` (int, default `6`, range 1 to 16): how many hue buckets.
- `drift` (float, default `0.5`, range 0 to 1, accepts %): how far each bucket's hue can drift, 0-1 of the colour wheel.

### `bit_plane`

keeps only one bit-plane of the image — a single binary slice of the colour data — so the image becomes a stark black-and-white pattern of that bit. harsh, posterised, x-ray-like.

- `plane` (int, default `random 1-6 if omitted`, range 0 to 7): which bit plane. low planes are noisy and detailed, high planes are chunky shapes.

### `hist_kidnap`

re-maps the image's brightness distribution onto a new shape, so the tonal balance is stolen and replaced. ramp inverts or stretches tones, flat equalises them, bimodal splits the image into dark and light halves.

- `target` (enum, default `ramp`): the shape the brightness distribution is forced into. values: `ramp`, `flat`, `bimodal`

### `row_echo`

copies random rows of the image down to the rows below them, so horizontal bands repeat and stutter downwards like a stuck tape.

- `echoes` (int, default `6`, range 1 to 30): how many rows get echoed.
- `max_gap` (int, default `60`, range 1 to 200): how far down an echo can repeat, in pixels.

### `blur`

parametric blur: one effect, the mode picks the type. gaussian is the everyday soft focus, box is the cheap flat one, motion smears along an angle, radial zooms out from the image centre. radius is pixels, no cap — nothing breaks up to 500 (measured Dec 5, 2026: gaussian/box/radial flat vs radius, motion ~2 s at radius 200 full res, ~5.5 s at 500; previews at 800px stay under a second). motion is the slow/heavy one at large radius and full res.

- `mode` (enum, default `gaussian`): which blur: gaussian softens evenly, box averages flatly, motion smears along angle, radial zooms out from the image centre. values: `gaussian`, `box`, `motion`, `radial`
- `radius` (float, default `8`, range 0 and up (no cap)): how far the blur reaches, in pixels. 0 is no blur at all. gaussian and box cost the same at any radius; motion time grows with radius; radial cost is flat.
- `angle` (float, default `0`, range 0 to 360): motion only: the smear direction in degrees, 0 is horizontal, 90 is vertical. ignored by the other modes.

### `edges`

edge detection: a grayscale edge map as a layer, so it blends like anything else — the first half of cel shading (edges + invert + gaussian blur, layered with a blend). modes are the classic single-convolution detectors; canny is a later multi-stage step and is not here. magnitudes are normalised per mode, so threshold means the same thing in every mode.

- `mode` (enum, default `sobel`): which detector: sobel is the standard 3x3 gradient, scharr its sharper rotationally-tuned cousin, prewitt the uniform-weight sobel, roberts the 2x2 diagonal (thin, noisy, vintage), laplacian the second derivative (thin lines, no direction). values: `sobel`, `scharr`, `prewitt`, `roberts`, `laplacian`
- `threshold` (float, default `0.1`, range 0 to 1, accepts %): how strong an edge must be to show, 0-1. pixels below it are cut to black. 0 shows everything, higher keeps only the strongest outlines.
- `invert` (bool, default `false`): true flips the map: black edges on white instead of white edges on black.

### `invert`

colour inversion: 255 minus the value on every channel. no parameters — a partial inversion is the blend opacity.

### `grayscale` (rust core only)

grey in one step: rec.709 luminance in all three channels, keeping the brightness. no parameters. renders only with `GIGGLE_RUST_CORE=1` — the python engine raises a clean error for it.

### `pixelate` (rust core only)

chunky pixels: one pixel per size×size block, nearest-neighbour upsample. size 8 is the classic chunky look, 2 is barely there, 64 is abstract. renders only with `GIGGLE_RUST_CORE=1`.

- `size` (int, default `8`, range 1 to 64): the block size in pixels. 1 is the original image.

### `rotate` (rust core only)

quarter-turns clockwise. 1 is 90°, 2 is upside down, 3 is 270°, 0 is the original. non-square images rotate, then resize back to the original size. renders only with `GIGGLE_RUST_CORE=1`.

- `turns` (int, default `1`, range 0 to 3): how many quarter-turns clockwise.

### `mirror` (rust core only)

a mirror fold: horizontal folds the left half onto the right, vertical folds the top onto the bottom. not a flip — both halves become the same side. renders only with `GIGGLE_RUST_CORE=1`.

- `axis` (enum, default `horizontal`): which fold. values: `horizontal`, `vertical`

### `lcd` (rust core only)

lcd ghosting: several copies of the image, each rolled sideways a little and with its channels rotated, averaged together. the old lcd-monitor smear. renders only with `GIGGLE_RUST_CORE=1`.

- `copies` (int, default `3`, range 2 to 8): how many copies are averaged. more copies is a softer, wider smear.
- `offset` (float, default `0.02`, range 0 to 0.2, accepts %): how far apart the copies sit, as a fraction of image width. 0.02 is a faint ghost, 0.2 is a wide smear.

### `polygon` (rust core only)

kaleidoscope fold: the image folded around its centre into a wedge, repeated around the circle. 6 is the classic hexagon, 3 is a triangle, 12 is nearly a mandala. renders only with `GIGGLE_RUST_CORE=1`.

- `segments` (int, default `6`, range 3 to 12): how many wedges the circle is folded into.

### `noise` (rust core only)

uniform per-pixel, per-channel noise in [-amount, +amount]. 0.2 is film grain, 1.0 is a snowstorm. renders only with `GIGGLE_RUST_CORE=1`.

- `amount` (float, default `0.2`, range 0 to 1, accepts %): how strong the noise is. 0 is no noise at all.

### `scan` (rust core only)

a swipe: a random horizontal band smeared along an angle by length pixels, the rest of the image untouched. the glitché scan drag, as a layer. renders only with `GIGGLE_RUST_CORE=1`.

- `band` (int, default `48`, range 8 to 512): how tall the smeared band is, in pixels.
- `length` (int, default `120`, range 0 to 512): how far the band smears, in pixels. 0 is no smear at all.
- `angle` (float, default `0`, range 0 to 360): the smear direction in degrees, 0 is horizontal, 90 is vertical.

## blends — `blend <blend> <opacity>`

the blend modes are Photoshop's blend mode suite — the fade was originally inspired by Photoshop layer blending. `fade` is accepted as a synonym for `blend` and means exactly the same thing.

default is `normal 1.0`. opacity is 0–1.

- `normal` — the new layer replaces the old image outright (at the given opacity).
- `multiply` — darkens: multiplies the old and new images together. good for deepening shadows and staining colour.
- `screen` — lightens: the inverse of multiply. good for glows, ghosts, and lifting the image.
- `overlay` — darkens darks and lightens lights, keeps midtones. good for texture and contrast.
- `difference` — absolute difference between old and new. inverts and solarises where the layer changed things.
- `add` — adds the new layer to the old. brightens, can blow out to white.
- `hard_light` — like overlay but driven by the new layer instead of the old. strong, punchy, high contrast.
- `darken` — darkens: keeps the darker of the old and new pixel. good for dropping a layer into shadows without touching the lights.
- `lighten` — lightens: keeps the lighter of the old and new pixel. good for letting bright marks through and ignoring dark ones.
- `color_dodge` — lightens hard: divides the old image by the inverse of the new. blows out fast — best at heavy transparency.
- `color_burn` — darkens hard: the inverse of color dodge. crushes toward black — best at heavy transparency.
- `linear_burn` — darkens by adding the two images and subtracting white. flatter and darker than multiply.
- `soft_light` — a gentle overlay: darkens darks and lightens lights softly, keeps midtones. good for subtle texture and tone.
- `vivid_light` — a hard overlay: color burn below midtone, color dodge above. strong contrast, posterises fast.
- `linear_light` — adds twice the new layer minus white. brightens and darkens harder than overlay, flatter than vivid light.
- `pin_light` — replaces the old pixel with the new one only where the new one is extreme — below midtone it keeps the darker, above it the lighter. good for swapping detail in and out.
- `hard_mix` — vivid light thresholded to pure black or white. the harshest blend — posterised, no in-between.
- `exclusion` — like difference but softer: midtones go grey instead of black. good for washy inversions.
- `subtract` — subtracts the new layer from the old. darkens toward black, clips.
- `divide` — divides the old image by the new. brightens hard; dividing by zero gives white, never an error.

deferred, not yet implemented: the colour blends `hue`, `saturation`, `color`, `luminosity` (they need colour-space work, not per-channel math) and `dissolve` (stochastic — maybe).

## ascii palettes — `palette <name>` on `ascii` / `ghost_ascii`

characters are listed darkest to brightest — the first character is the darkest cell, the last is the brightest. leading spaces count: a space means that cell draws nothing. `ghost_ascii` also accepts `random`, which picks a different palette each render.

| palette | characters (darkest → brightest) | notes |
|---|---|---|
| `dense` | ` .:-=+*#%@` | full greyscale ramp, 10 chars |
| `sparse` | `  ..::##@@` | mostly empty, then dots, colons, hashes |
| `brutal` | ` .#` | almost all black or white, 3 chars |
| `matrix` | ` .01` | 0s and 1s |
| `baroque` | ` .·:;!|/\(){}[]~@` | punctuation ramp |
| `wet_socks` | `  ~` | mostly blank with `~` marks |
| `wet_socks_2` | `   ~~~≈≈≋Ω` | blank, tildes, then wavy marks and omega |
| `liturgical` | ` .:;coO0@` | letters and punctuation, churchy |
| `meat_printer` | ` ░▒▓█` | block shading, 5 levels |
| `aphasia` | `  ..??!!` | dots, question and exclamation marks |
| `low_tide` | `  ,.~≈≋@` | commas, tildes, wavy marks |
| `braille_fog` | ` ⠁⠃⠇⠧⠷⠿` | braille dots, increasing density |
| `debt` | `  .i1$€£` | currency marks at the bright end |
| `static_litany` | `  .:lILX#` | letters and hash, tv-static feel |
| `moth_ball` | `  .oO0@` | circles growing to @ |
| `phoneme_soup` | `  əɪʊæɔŋʃ` | IPA phonetic symbols |

characters come from `gigglebitch/filters/ascii.py` (`PALETTES`), darkest to brightest. if a glyph does not render on your system, that is the font — the engine draws with Menlo if it can find it, otherwise the default font, and some fonts lack braille / IPA / wavy characters.

## palette modes — `palette <name> mode <mode>` on `ascii` / `ghost_ascii`

*(hand-written section — not registry-generated.)*

a palette is a set of characters, and the mode decides how the set is read. the mode is written on the layer that uses the palette, right after the palette name — `palette alphabet mode density` — not saved with it, except that a saved palette can carry a *default* mode (`/palette save` with a default mode), which applies when the line omits `mode`; a `mode <mode>` on the line always overrides the default. no default set means `ramp`.

- `ramp` (default) — characters in written order, darkest to brightest. today's behaviour.
- `density` — the engine measures each glyph's ink (rendered once at 64px with the render font) and sorts the set by it, least ink darkest. an alphabet orders itself: `i`, `l` near the dark end, `m`, `w` near the bright end. space always stays first (it means draw nothing). duplicates collapse. a glyph the font cannot draw at all (zero ink) is dropped from the ramp and reported as a warning — on the render box the default font draws a tofu box for missing glyphs, so the drop rarely fires there; it exists for fonts that render missing glyphs blank.
- `second` — brightness picks a band of 3 characters around the brightness index, and a second measurement picks within it: `second_detector saturation` (default — saturated cells take the brighter character in the band) or `second_detector edges` (detailed cells take the brighter one). palettes with fewer than 3 characters degrade gracefully — the band is the whole palette.
- `bag` — brightness sets the odds and any character can appear: each character's weight is a gaussian around the brightness value (sigma 0.2 of the palette). a dark cell usually draws a dark character and sometimes a bright one. `bag` subsumes `stochastic` — set both and `bag` wins, `stochastic` is ignored with a warning.

examples:

```
layer ascii palette alphabet cell 10 palette_mode density
layer ascii palette dense cell 10 palette_mode second second_detector edges
layer ascii palette dense cell 10 palette_mode bag
layer ghost_ascii palette alphabet cell 12 palette_mode density
```

ramps work best short (2–12 characters); sets can be long — saved palettes allow up to 64 characters. a long ramp is mush, not an error.

## jitter + rotation — `jitter`, `jitter_dist`, `rotation` on `ascii` / `ghost_ascii`

*(hand-written section — not registry-generated.)*

`stochastic` wobbles *which* glyph a cell gets. `jitter` wobbles *where* the glyph is drawn — each glyph at its cell origin plus a random offset, so the grid dissolves. the two are independent: turning jitter on never changes which glyphs are picked.

- `jitter 0.0..` in cell units, default `0.0`, no upper limit. `0` is the grid. `0.25` loosens it. `0.5` lets a glyph reach the edge of its cell. `1.0` lets it land in a neighbouring cell. past `0.5` glyphs overlap and collide; the later-drawn glyph wins, which biases the bottom-right of any clump. past ~0.7 the image stops reading as text-art and starts reading as scattered marks — a legitimate endpoint, not a bug. accepts `%`: `jitter 50%` is half a cell.
- `jitter_dist uniform|normal|triangular`, default `uniform`. uniform is bounded and even. normal clusters near the grid position (clipped to the jitter distance, so the maximum displacement stays a guarantee). triangular sits between the two.
- `rotation 0.0..` in degrees, default `0.0`, no upper limit. each glyph is rotated by a random angle between `-rotation` and `+rotation` degrees, drawn from the same jitter stream — the same seed gives the same scatter and the same tilt. rotation is slower to render than jitter alone, because each glyph is drawn on its own tile.
- jitter and rotation are seeded like everything else: the same seed gives the same scatter. `jitter 0.0 rotation 0.0` renders byte-identical to no jitter at all.

examples:

```
layer ascii palette dense cell 10 jitter 0.25
layer ascii palette dense cell 10 stochastic true jitter 0.5
layer ascii palette dense cell 10 jitter 0.5 jitter_dist normal
layer ascii palette dense cell 10 rotation 15
layer ghost_ascii palette wet_socks dim 0.35 jitter 1.0
```

## detectors — `detector <name>` on `ascii` / `ghost_ascii`

- `lightness` — brightness
- `darkness` — inverted brightness
- `edges` — where detail is
- `saturation` — where colour is strong

## fades — the blend is the fade

the blend *is* the fade: the blend name is the fade type, the opacity after it is the fade amount. syntax is `blend <blend> <opacity>` at the end of a layer line (`fade` means the same thing), default `normal 1.0`. the blend picks HOW the layer and what's underneath combine, the opacity picks HOW MUCH of the layer shows — its transparency relative to the original image. the 20 fade types are the 20 blends listed above — `normal`, `multiply`, `screen`, `overlay`, `difference`, `add`, `hard_light`, `darken`, `lighten`, `color_dodge`, `color_burn`, `linear_burn`, `soft_light`, `vivid_light`, `linear_light`, `pin_light`, `hard_mix`, `exclusion`, `subtract`, `divide` — each one a different way a layer fades into the one below it. the blend modes are Photoshop's blend mode suite.

other fade-like controls, secondary to the blend:

- `feedback decay 0.4..0.8` (default 0.6) — how fast each echo generation fades. lower = echoes die quickly, higher = long trails.
- `ghost_ascii dim 0.2..0.6` (default 0.35) — how dim the underlying image is under the glyphs. lower = glyphs dominate, higher = the photo shows through.
- `ghost_ascii glyph_opacity 0.3..1.0` (default 1.0) — how solid the glyphs are.
- `channel_smear mode max` or `channel_smear mode mean` — `max` is a hard trailing edge, `mean` is a soft blurred trail.

## getting help from the bot

- `/dsl` — full cheat sheet in Discord
- `/dsl query:<name>` — help on one effect, blend, palette, detector or keyword, e.g. `/dsl query:scanline`, `/dsl query:overlay`, `/dsl query:wet_socks`, `/dsl query:layer`, `/dsl query:blend`, `/dsl query:fade`, `/dsl query:mode`
- in a `/preset build` thread, send `help <name>` — e.g. `help scanline` — and the bot answers with that filter's help instead of spending a turn on it.

the bot reads the registry (`GET /builder/primitives`); this sheet is hand-maintained against the same registry, so the two can drift — a coverage test in the api repo checks that every effect, blend, palette, detector, and keyword in the registry is mentioned here, until bacchus-nauer generates the sheet.

## custom palettes

*(hand-written section — not registry-generated. the registry lists the 16 shipped palettes above; custom palettes are saved per user/server and change at runtime.)*

a custom palette is a named character string, darkest to brightest, saved like a preset. the shipped palettes above are system entries in the same store (seeded on startup, never overwritable or deletable) — the table is the source of truth, and a render hands the resolved characters to the engine explicitly, never by editing the engine's palette dict:

- `/palette save <name> <characters>` — e.g. `/palette save inkblot " .#@"`. characters 2–64, at least one non-space. name lowercase `[a-z0-9-_]`, max 64 chars. an optional default mode (`/palette save <name> <characters> default_mode:density`) sets the palette's default reading mode — a line without `mode <mode>` after the palette name reads it that way; `mode <mode>` on the line overrides it. no default means `ramp`.
- `/palette list` — yours, then the server's, then the shipped ones, each labelled.
- `/palette delete <name>` — deletes one of yours. shipped palettes can never be deleted.
- `/palette share <name>` — contributes one of yours to this server, so anyone here can use it.
- layers resolve user > server > global, same as presets: your palette shadows a server or shipped one of the same name for you. a custom palette cannot take a shipped name — saving one called `dense` is rejected.
- use it anywhere a palette goes: `ascii palette inkblot` or `ghost_ascii palette inkblot`, in a `/glitch` dsl, in a saved preset, or in a `/preset build` thread turn. an unknown palette name is a clean error naming the palette, never a silent fall back to `dense`.
- `/dsl query:<name>` shows a custom palette's characters, e.g. `/dsl query:inkblot`.

font note: glyphs are drawn with Menlo if installed, otherwise PIL's default font. unusual characters (braille, IPA, symbols) may draw blank in some fonts — the api cannot reliably check coverage, so it warns generically instead of claiming per-character results. if a palette looks wrong, try simpler characters first.
