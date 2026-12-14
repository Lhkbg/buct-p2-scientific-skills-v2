# Series planning and invariant protocol

Read runtime inputs/output contract first. Package examples are synthetic schemas, never prepared scientific answers.

## 1. Brief — exact delivery and editability

Create `/app/work/brief.json` or Markdown with exact `case_id`, all requested figure filenames/formats/counts/nested paths, language, canvas/orientation, operation (initial/add/replace/style), supplied figures, allowed/reference-only assets, exact science, object/stage counts, arrows/connectors, preview and editability requirements, and known unknowns.

Decide between:

- `native_only`: all scientific objects/source shapes/text remain editable; any raster image fails.
- `mixed`: approved raster science is hash-locked and native labels/connectors/frames/stage tags/layout remain editable. State `native_overlay + embedded_raster`; never call it fully editable vector.

If all scientific objects must be editable, set `require_full_editability`/the contract's equivalent and do not use raster science. Obtain native sources rather than wrapping pixels.

## 2. Facts — science, assets, and style remain separate

Create an atomic ledger:

- **Scientific facts:** exact labels/qualifiers/units/symbols, node identities, directionality, object counts, stage order. Obtain counts from task/manifest/annotations, never visual guesses or pixel segmentation.
- **Style facts:** palette, typography, stroke widths/caps/joins, icon rendering, spacing/orientation. Separate measured reference facts from proposed choices.
- **Asset facts:** approved ID, path/source hash, role, native/raster/raster-in-SVG kind, allowed stages, authoritative scientific count and authority, referenced raster-layer hashes, crop/placement, and required outputs.

Reference-only images guide appearance but never become stage content. Raster does not become editable vector by embedding it. Do not change a qualifier/count/topology for style.

## 3. Persistent specification and mapping

Copy/adapt the three synthetic examples into `/app/work` and replace all values/zero hashes. Maintain `asset_id → stage_id/object role → source hash` across revisions. `reference_only` assets cannot be composed.

Native source shapes/text remain native, with IDs and `url(#id)` references namespaced. Palette tokens and explicit `color_map` entries make recoloring auditable. Mixed direct PNG/JPEG sources become embedded raster layers with byte/decoded-pixel hashes. Raster-in-SVG preserves native source content and embeds each image; external layer bytes need `raster_layer_sha256` locks.

For every raster stage, set both asset `scientific_object_count` plus `scientific_object_count_authority` and the stage's `invariants.scientific_object_counts` entry. These must match. `<image>` count is only a layer count.

Use `stage_order`, `stage_count`, `connector_ids`, `asset_use_counts`, per-stage structural `object_counts`, `scientific_object_counts`, and `required_text`. Include every contractually required count/text. Additional native exact labels belong in `labels`; native frames and stage/connector tags remain SVG elements.

Generative tools are optional for allowed visual assets only when actually available. Never generate exact labels, topology, counts, or quantitative evidence. Record tool/prompt/seed/version when exposed, inputs/outputs/hashes and selection.

## 4. Compose, render, inspect

Run `compose` per `references/cli-and-schema.md`, with exact output/preview names. Use `compose-set` for multiple figures. Direct raster crop is decoded-pixel deterministic and source/derivative hash-locked; unsupported SVG crop fails explicitly.

Inspect actual PNGs with an image reader: asset identity, counts from authority, order, exact text, arrows, clipping/crop, font substitution, spacing and style consistency. If no renderer/image reader exists, preserve SVG and report unperformed inspection honestly. A successful render is not scientific approval.

## 5. Revise with spec + asset-map + style diff

1. Copy prior spec/map/style into a new work revision; never overwrite inputs/prior evidence.
2. Update only intended fields and explicit `change` reason/authority. Asset bytes replacement requires a new path/hash and any changed external layer locks. Preserve unaffected mappings.
3. Run `diff` with before/after spec, assets and style. Inspect added/removed/changed records and whole-file/content hashes. Asset-map-only replacement and style-only revision must appear even with unchanged spec.
4. Recompose the **whole affected series**, render and inspect. Run `validate` on actual delivered SVGs after copy/rename.
5. Final validation regenerates expected SVG from current spec/map/style and actual source bytes and compares canonical content. This bounds all native/source scientific text, paths/geometry, colors/transforms, raster data, connectors, frames and canvas. Same-count or undeclared-science tamper fails.
6. Reconcile every scientific change with authority. Unexpected text/count/topology/order/orientation/style changes are errors.

Deliver requested figures/previews, reusable map/style, source/change records, full revise diff, final validation, and task-level `/app/output/result.json` from the actual dynamic contract. Helper/set results and relative artifact indexes are companion evidence only.
