# CLI and manifest schema

Keep generated artifacts outside the Skill. Replace example hashes and font placeholders with actual values. `replace` selects native SVG or raster from the original filename; `audit` supports both. Exit 0 is full pass, exit 2 is expected failure or incomplete required verification, and exit 3 is unexpected.

```bash
python scripts/label_editor.py replace \
  --input /app/work/original.svg --manifest /app/work/labels-zh-CN.json \
  --output-dir /app/work/labels-zh-CN --preview

python scripts/label_editor.py replace \
  --input /app/work/original.jpg --manifest /app/work/raster-labels-en.json \
  --output-dir /app/work/labels-en --output-format tiff \
  --output-name nested/actual-name.tiff --preview-name nested/actual-name.png

python scripts/label_editor.py audit \
  --original /app/work/original.jpg --edited /app/output/nested/actual-name.tiff \
  --manifest /app/work/raster-labels-en.json --report /app/work/final-audit.json
```

Add `--ocr-lang chi_sim+eng` (or an actually installed appropriate language) for fallible OCR. SVG replacement requires `--preview` with OCR; raster always writes a preview. `--overwrite` protects existing generated/requested output names. JPEG output is intentionally rejected: only lossless PNG/TIFF preserve non-target decoded pixels. `--output-name`/`--preview-name` are relative and may contain nested directories.

## Outputs

- Native SVG: `labelled.svg` (or requested SVG name), optional `original.png` and `labelled.png`.
- Raster: requested lossless `labelled.png`/`labelled.tiff` (or nested requested name), separate `preview.png`, and `original.png`.
- `label_manifest.resolved.json`: exact strings, masks, sampled/declared backgrounds, font file/hash/index, measured line widths, tested sizes, selected size/baseline/rotation.
- `change_record.json`: mode, exact before/after strings, language, source hash, authoritative masks and background policy.
- `audit.json`: exact source/target checks, deterministic raster rerender or non-target SVG XML hashes, pixel preservation, metadata and optional OCR/font evidence.
- `result.json`: helper-only status, tri-state `all_pass`, editability, limitations, and portable relative artifact references. Populate the actual task output contract separately.

Raster editability is `raster_non_editable + native_label_layout_json`. The resolved JSON is editable label/layout source, not editable scientific pixels. `editable_output_required: "fully_editable_vector"` therefore produces partial/unmet evidence rather than a false vector claim.

## Shared fields

`source_sha256` anchors exact input bytes. `target_language` is one BCP-47-like tag; every `language_version` must equal it. One manifest represents one requested output language; never emit source/bilingual/extra-language versions without separate authority. `font` requires `family`, local `file`, positive `size` and `min_size`; optional `index` selects a TTC face, `line_spacing` defaults to 1.2, and `fill` defaults to black. A label may provide a partial `font` override.

Every `labels[]` entry requires unique `id`, exact `original`, exact `target`, `location`, `language_version`, and authoritative edit geometry. `original` is an authority assertion for raster (not OCR-derived); native SVG additionally requires unique `object_id` and verifies original text exactly. Optional `anchor` is `start`, `middle`, or `end`; `vertical_align` is `top` or `middle`.

The editor verifies cmap coverage, measures with Pillow at 4× resolution, and tries sizes downward in 0.5-unit increments to `min_size`. Maximum line width and the complete multiline block, including rotation, must fit. Empty explicit lines retain spacing. Missing glyphs and overflow fail before output.

## Native SVG geometry and output

`edit_mask` is one `x/y/width/height` rectangle in the target text's SVG user coordinates and within the root viewBox. Native output uses absolute `<tspan x= y=>` positions for explicit multiline text and `xml:space="preserve"`. Target transforms and untouched attributes survive.

The audit removes only declared target text objects from canonical original/edited XML and compares everything else. With previews, changes are permitted only inside masks plus a recorded 2-pixel antialias margin. A target/ancestor transform makes the required automatic comparison `not_feasible`; `all_pass` becomes `null` and helper status `partial` until independent review.

An independent review JSON contains `status: "approved"`, `reviewer`, `scope: "transformed_non_target_pixels"`, an existing `evidence` reference, `original_png_sha256`, and `edited_png_sha256`. Supply it with `--independent-review`. Hash mismatch or missing evidence fails.

SVG previews use installed `rsvg-convert` or ImageMagick. The renderer normally receives a family name rather than the measured file. `renderer_fonts` records `fc-match` results and selected font hashes; `require_renderer_font_match: true` makes substitution/unverifiability fatal. Raster drawing always uses the explicit local file.

## Raster geometry, background, and metadata

Raster coordinates are decoded pixels. Authorization may be:

- `edit_mask`: one rectangle, or an object with `points` for a polygon;
- `edit_rectangles`: additional rectangles;
- `edit_polygon`: one point list such as `[[x,y], [x,y], [x,y]]`;
- `edit_polygons`: additional polygons.

Multiple shapes are a union. Masks must be in bounds and cannot overlap another label's mask. `layout_box`, when supplied, must be wholly authorized and constrains fitting inside a complex mask. `rotation` is degrees and rotated labels are centered in the authorized/layout rectangle. Raster RGB/RGBA/L/LA modes are supported; other modes require authoritative preprocessing.

Every raster label needs a global or per-label `background`:

```json
{"mode": "solid", "color": "#FFFFFF"}
{"mode": "sample", "sample_rect": {"x": 10, "y": 10, "width": 20, "height": 20}}
{"mode": "sample", "sample_rects": [{"x": 10, "y": 10, "width": 20, "height": 20}]}
{"mode": "edge_median", "sample_width": 2}
```

Sampled backgrounds use per-channel medians of actual decoded source pixels. Solid/sample/edge reconstruction occurs only inside the label's mask. Text is drawn from exact authoritative strings using the selected local font; antialiasing is clipped to the mask. A final mask composite guarantees exact non-target decoded pixels. No generative repair or label generation is built in.

PNG compression and TIFF LZW are lossless. Dimensions/mode and source DPI/ICC are retained; supported PNG textual and EXIF metadata are retained. `output_dpi` can set an explicit required positive DPI/pair. The audit compares dimensions/mode, required DPI, ICC, deterministic full rerender, and exact outside-mask pixels. Exact target identity comes from deterministic rerender plus manifest authority, not pixel counting or OCR inference.

Visual inspection remains necessary for readability and scientific approval. The helper does not generate PDF and never calls raster output editable vector.
