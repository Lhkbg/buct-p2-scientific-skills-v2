# CLI and schema

Run from any directory; paths below are examples. Keep generated artifacts outside the Skill. Exit 0 is success, exit 2 expected validation/hash/count/editability/render/audit failure, and exit 3 unexpected.

```bash
python scripts/series_tool.py compose \
  --spec /app/work/series-spec.json --assets /app/work/asset-map.json \
  --style /app/work/style-config.json --output-dir /app/work/composed \
  --output-name nested/actual.svg --preview-name nested/actual.png \
  --previous-spec /app/work/previous-spec.json \
  --previous-assets /app/work/previous-assets.json --previous-style /app/work/previous-style.json \
  --preview

python scripts/series_tool.py validate \
  --spec /app/work/series-spec.json --assets /app/work/asset-map.json \
  --style /app/work/style-config.json --figure /app/output/nested/actual.svg \
  --report /app/work/final-validation.json

python scripts/series_tool.py diff \
  --before-spec /app/work/previous-spec.json --after-spec /app/work/series-spec.json \
  --before-assets /app/work/previous-assets.json --after-assets /app/work/asset-map.json \
  --before-style /app/work/previous-style.json --after-style /app/work/style-config.json \
  --output /app/work/revise-diff.json
```

`--output-name`/`--preview-name`, or spec `output_filename`/`preview_filename`, select exact relative nested names. Existing generated/requested outputs require `--overwrite`. Helper artifact references are relative.

## Multiple figures

`compose-set` accepts a JSON object with `figures[]`; each entry requires `spec`, `assets`, `style` paths relative to the set file, plus optional `output_dir`, `output_name`, `preview_name`, and `preview`:

```bash
python scripts/series_tool.py compose-set --set /app/work/set.json \
  --output-dir /app/work/set-output --preview
```

Every entry runs the full compose/audit path. `series-set-result.json` records actual figure count, per-figure relative artifacts and editability. It does not replace the runtime output contract.

## Composition outputs

- Requested `series.svg` or nested SVG; requested `series.png` when `--preview` succeeds.
- `asset_map.resolved.json`, `style.resolved.json`: current reusable configuration.
- `source_record.json`: configuration/source/layer hashes, roles/kinds, native tag counts, authoritative raster scientific counts, crop/placement transforms, and required output filenames.
- `change_record.json`: requested change, editability, prior hashes and revise-diff reference.
- `revise-diff.json`: emitted when `--previous-spec` is supplied; optional previous map/style arguments add those diffs.
- `validation.json`: full current-configuration canonical comparison, stage/count/order, text, connector, canvas and preview evidence.
- `result.json`: helper status, editability and portable relative artifacts plus limitations.

PNG preview uses installed `rsvg-convert` or ImageMagick; unavailable rendering fails. Rendering success is not visual approval.

## Asset map and editability modes

`assets[]` requires `id`, manifest-relative `path`, lowercase source `sha256`, `source`, `role` (`stage` or `reference_only`), and `allowed_stages`. Optional `kind` is `native_svg`, `raster`, or `raster_svg` and must match decoded content.

- `asset_mode: "native_only"` (default) rejects all raster/image content and delivers `native_editable_vector`.
- `asset_mode: "mixed"` accepts native SVG, PNG/JPEG, and SVG containing PNG/JPEG `<image>` layers and delivers `native_overlay + embedded_raster` when any raster science is present.
- `require_full_editability: true` or `editability_required: "fully_editable_vector"`/`"all_objects_editable"` fails with raster science. Use native sources instead.

Optional native `object_counts` uses SVG tag names such as `rect`, `circle`, `path`, `text`, and `image`; structural groups/definitions are excluded. These are structural counts, not inferred scientific counts.

Every raster or raster-in-SVG stage asset additionally requires nonnegative integer `scientific_object_count` and nonempty `scientific_object_count_authority`. The matching `spec.invariants.scientific_object_counts[stage_id]` must equal it exactly. Never derive these values from pixels or `<image>` counts.

Raster bytes are embedded as data URIs with source and decoded-pixel SHA-256 markers. External images referenced by raster-in-SVG require ordered `raster_layer_sha256` matching every referenced image's bytes. Base64 data-URI layers are already bound by the SVG source hash and also receive layer hashes. Hash mismatch fails before composition.

Direct PNG/JPEG `stage.crop` uses integer `{x,y,width,height}` source-pixel bounds. The helper decodes, crops, embeds a lossless PNG derivative, and records original/cropped byte and pixel hashes. Other SVG/raster-in-SVG crops currently fail explicitly. All stages record `translate`, `scale`, `preserveAspectRatio`, source/crop view boxes, and output placement.

## Style

`palette` maps stable token names to `#RRGGBB`; `text` and canvas background token must exist. `typography` requires `font_family`, `font_size`, `stage_label_size`, `connector_label_size`; optional `font_weight`/`line_height`. `strokes` requires positive `default_width`, `arrow_width`, `icon_width`, valid `linecap`/`linejoin`.

Source assets use palette tokens or explicit `color_map` mappings. `none`, `currentColor`, `url(#...)`, and listed `allowed_literal_colors` are accepted. Unmapped colors fail. Scripts, foreignObject and CSS style blocks are rejected. Optional `rendering` records icon/object rendering decisions. Font-family rendering still requires actual preview inspection for substitution.

## Series specification and native overlays

`canvas` requires numeric `width`/`height`, matching `orientation`, and palette `background`. Each stage requires `id`, `asset_id`, `x/y/width/height`; optional exact `label`, `preserveAspectRatio`, `crop`, and `frame`. Stages lie within canvas. Frame is `true` or `{color, width}` and creates a native rectangle. Source groups use deterministic affine placement.

Each connector requires unique `id`, `from`, `to`; optional `route` (`straight`/`elbow`), `label`, `directed`, palette `color`. Connectors and directed triangular arrowheads are native paths. `labels[]` supports exact `text` including explicit `\n`, `id`, `x`, `y`, `anchor`, optional `font_size`; stage/connector labels are also native text.

`invariants` requires exact `stage_order`. Add `stage_count`, `connector_ids`, `asset_use_counts`, per-stage native tag `object_counts`, authoritative raster `scientific_object_counts`, and exact `required_text`. Required text matching is multiplicity-aware. Canonical final comparison covers all native/source text even when not listed in `required_text`.

`change` identifies `initial`, `add`, `replace`, or `style` and reason/authority. `case_id`/title enter SVG metadata. Helper results remain separate from the task-level dynamic contract.

## Full final comparison and diff

`validate` recomposes expected output from current spec/map/style and actual source bytes, canonicalizes expected/delivered XML, and compares SHA-256/content. Pretty-print whitespace outside text is ignored; scientific text and source geometry, raster bytes/hashes, IDs, transforms, styles, connectors, frames and canvas are not. Same-count path edits, undeclared labels, raster replacement, connector edits and style/canvas tamper fail.

`diff` retains original spec-only CLI compatibility. Optional before/after maps add per-asset field/hash changes and whole-map content hashes; optional before/after styles add style changes and content hashes. An unchanged spec does not hide asset-map-only replacement or style-only revision.
