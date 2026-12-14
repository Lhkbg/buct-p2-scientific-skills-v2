# Exact label-editing workflow

Package figures/manifests are explicitly synthetic examples, not translations or scientific answers.

## 1. Establish authority, language, and delivery scope

Read the original figure and actual runtime task/output contract. Require authoritative replacement strings for every target, or a user-confirmed terminology table plus explicit object-to-entry mapping. Record source ID/path/SHA-256, source language, exactly requested target language, terminology authority, font/layout, masks, output filenames/formats, DPI/metadata, preview, and editability requirements.

Never invent/back-translate a label, shorten a qualifier, expand an abbreviation, replace a symbol, or create an unrequested bilingual/source/extra-language version. Create one manifest per explicitly requested output language. `target_language` and every `language_version` must match. OCR can audit a render but cannot establish the original/target authority.

## 2. Build the authoritative label manifest

For every replacement record stable `id`, exact `original`/`target` including case, punctuation, Greek/symbols, units and qualifiers, original `location`, `language_version`, and authorized edit geometry. Native SVG requires a unique existing `<text id>`. Raster labels use decoded-pixel rectangles/polygons/unioned masks and do not need fabricated object IDs.

Use explicit `\n` for authoritative line breaks. The tool does not silently wrap/delete spaces. It checks the selected local font cmap and measures every line, reducing size in bounded 0.5-unit steps only to `min_size`. Overflow and missing glyphs fail. Raster rotation is optional and fitted within the authorized region. Complex raster masks may use a wholly authorized `layout_box`.

## 3. Native replacement or deterministic raster reconstruction

For native SVG, preserve all non-target shapes, text, IDs, transforms, connectors and structure. Only target text content/layout attributes change. Existing embedded raster does not become editable vector.

For PNG/TIFF/JPEG originals, decode actual pixels with Pillow. Authorize only exact mask interiors. Declare a solid background or authoritative sample rectangles/edge sampling; sampled colors are deterministic per-channel medians. Reconstruct the old-label background only inside each mask, then draw exact target strings with the selected local font. Do not infer scientific pixels from a generator. Optional external generative background repair, if separately authorized and available, remains in-mask only and requires complete mask/tool/prompt/seed/version/hash records; exact labels always remain deterministic.

Raster output is PNG or LZW TIFF. JPEG originals are exported losslessly after decoding; JPEG output is rejected because recompression changes non-target pixels. Preserve dimensions, supported mode, DPI/ICC and documented metadata. Inspect any metadata branch not covered by the helper and disclose limits. The resolved label/layout JSON is native editable layout source, but scientific raster pixels remain non-editable. A full-editability contract is unmet unless genuine native scientific source is supplied.

## 4. Render, audit, and inspect

Run `replace` as in `references/cli-and-schema.md`. SVG `--preview` renders original/edited PNGs. Raster always emits actual edited, preview, and original PNG/TIFF artifacts.

- SVG audit verifies exact original/target strings, language markers, and all non-target canonical XML. Pixel checks allow the declared mask and a recorded 2-pixel antialias margin.
- Raster audit deterministically rerenders from source pixels, exact strings, backgrounds, masks and font hashes, then compares full output and exact outside-mask pixels. It also checks dimensions/mode and required DPI/ICC.
- A transformed SVG target makes required pixel comparison `not_feasible`: `all_pass: null`, status partial, exit 2. Record an approved, evidence-bearing independent review bound to both preview hashes before treating verification as complete.
- OCR is optional and fallible. Whitespace normalization never removes punctuation, qualifiers, or symbols. Formulas, rotated text and mixed languages especially require visual review.

SVG font-family rendering can substitute a face different from Pillow's measured file. Review `renderer_fonts`; set `require_renderer_font_match` when exact fontconfig correspondence is contractual. Raster uses the explicit file directly. Neither renderer success nor OCR certifies scientific correctness.

## 5. Delivery

Inspect actual output for exact target-only language, glyphs, line breaks, rotation, spacing, contrast, overlap, mask boundaries and unchanged science. Rerun `audit` on the actual final path after copy/rename. Deliver requested figures/previews, resolved manifests, changes/source hashes, audits, independent review where needed, and honest limitations. Populate `/app/output/result.json` from the actual dynamic output contract; the helper result is only companion evidence.

Known boundaries: RGB/RGBA/L/LA raster modes, PNG/TIFF output, no built-in PDF, no generative repair, no editable scientific raster objects, and SVG transformed-pixel comparison requires independent review unless a future common-coordinate implementation is added.
