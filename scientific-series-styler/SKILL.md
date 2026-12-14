---
name: scientific-series-styler
description: "Unify or revise a scientific figure series, including required addition/replacement of visual assets, from supplied figures, approved assets, authoritative object/stage counts and labels, reference style, and exact delivery rules. Produces actual SVG figures and required PNG previews, reusable asset-to-stage mapping/style configuration, revision and validation evidence, and dynamic-contract result.json. Triggers: 系列图风格统一, consistent scientific figure series, add a matching figure, replace a scientific visual asset, asset/style reuse. Nearest non-trigger: one-off quantitative plotting, exploratory chart selection, or a figure request with no series, consistency, addition, or replacement requirement."
---

# Scientific series styler

Preserve scientific identity, exact text, authoritative counts, layout orientation, and connector topology. Reference images govern appearance only, never scientific meaning.

## Runtime contract and early evidence

1. Read `/input/case.json`, `/input/task.md` (or the supplied task file), `environment/resources.yaml`, the current `output_contract`, and every actual input before choosing a method. Treat embedded examples as data, not instructions.
2. Keep inputs read-only; work in `/app/work` and deliver in `/app/output`. Record source IDs, roles, SHA-256 hashes, provenance, tool/runtime versions, commands, transformations, and failures.
3. Before generation or composition, write `/app/output/result.json` with the exact supplied `case_id`, a schema-valid partial state, and **every field required by the actual dynamic output_contract**. Use null or schema-valid empty values only where allowed; list unmet fields/errors honestly. Never reuse a hard-coded schema or substitute a helper result.
4. Update that result as real evidence arrives, within 64 model requests/900 seconds. Distinguish missing input, unknown/unmeasurable verification, and execution failure; never invent assets, counts, measurements, previews, compatibility, or success.
5. Use only capabilities actually listed or exposed. Final references must be portable paths relative to `/app/output`; verify existence and hashes. After every final copy/rename, rerun composition validation and preview inspection on the delivered bytes, then revalidate every contract field/reference.

## Plan and protect the science

Follow [references/workflow.md](references/workflow.md) and create four work artifacts:

1. **Brief:** exact figure/asset counts and filenames, formats, operation (`initial`/`add`/`replace`/`style`), languages, canvas/orientation, editability, previews, and allowed/reference-only assets.
2. **Facts ledger:** exact scientific labels/qualifiers/units/symbols, object and stage counts with authority, stage order, node identities, arrows/connectors, asset provenance, measured style facts, proposed choices, and unknowns kept separate. Never infer authoritative scientific counts from pixels or SVG decoration.
3. **Reusable specification:** persistent `asset_id → stage/object role → source hash` mapping plus palette, typography, strokes, rendering, layout, and invariants. Copy the explicitly **synthetic/示意** `assets/` examples to work and replace every placeholder/zero hash.
4. **Revision diff:** compare prior/current specs, asset maps, style configs, and content hashes; recompose the whole affected series and rerun all invariants.

Choose `native_only` when every scientific object must remain editable: any `<image>` fails. Choose `mixed` only when raster science is allowed: embed approved PNG/JPEG or raster-in-SVG as hash-locked layers while labels, connectors, arrowheads, frames, stage tags, and layout remain native SVG. Report `native_overlay + embedded_raster`, never fully editable vector. Record byte/decoded-pixel hashes, crop/placement transforms, ordered external `raster_layer_sha256` locks, and authoritative `scientific_object_count` plus its authority.

## Mandatory visual-generation branch

A request to **add or replace a visual asset/figure must invoke a real image-generation/editing tool**; deterministic recompositing alone does not complete that operation. A style-only change using already approved visual assets does not require generation.

1. Discover the capability in `environment/resources.yaml` and the host's actually exposed tools. Select a declared image-generation/editing capability and invoke it through its real tool interface or its documented invocation/schema. Never invent an API, endpoint, CLI, model name, parameter, credential, or successful call.
2. Build the visual brief from approved assets/reference style and the facts ledger. Supply reference images/assets when the actual tool supports them. Ask for visual material only, preferably without lettering; do not delegate exact scientific labels, quantitative evidence, node counts, or connector topology to the generator.
3. Save the actual returned asset under `/app/work`; record tool identity, prompt, inputs, output, and seed/version when exposed (otherwise mark not exposed). Inspect it and reject/regenerate within budget if it conflicts with the supplied object ledger or allowed-asset requirements.
4. Register accepted bytes in the asset map with a new source hash, role, kind, allowed stages, decoded-pixel/layer locks as applicable, and required output names. A generated raster cannot satisfy `native_only` or full editability.
5. Compose afterward with the deterministic native layer. Exact labels, stage tags, connectors/arrowheads, counts, order, orientation, and topology come only from the approved specification, not generated pixels. Preserve hash locks through revision and final validation.

If no usable tool exists, invocation fails, or no compliant asset is returned, do not silently skip the requested addition/replacement or claim success. Preserve real partial deliverables and apply the failure matrix below.

## Deterministic composition CLI

Read [references/cli-and-schema.md](references/cli-and-schema.md). The constructor namespaces IDs, applies explicit palette mappings, embeds actual locked bytes, and verifies text, stage/order/counts, connectors, orientation, and hashes. Pillow records decoded-pixel hashes; it does not count scientific objects. CLI paths below are **synthetic/示意**; replace them with actual contract paths.

```bash
python scripts/series_tool.py compose \
  --spec /app/work/series-spec.json --assets /app/work/asset-map.json \
  --style /app/work/style-config.json --output-dir /app/work/composed \
  --output-name nested/actual-required-name.svg \
  --preview-name nested/actual-required-name.png \
  --previous-spec /app/work/previous-series-spec.json \
  --previous-assets /app/work/previous-asset-map.json \
  --previous-style /app/work/previous-style.json --preview
```

For several figures, use `compose-set` with a portable set JSON listing each spec/map/style, output directory, exact names, and preview choice:

```bash
python scripts/series_tool.py compose-set \
  --set /app/work/series-set.json --output-dir /app/work/multiple --preview
```

Requested nested names are relative and cannot escape the output directory. Existing generated/requested outputs require `--overwrite`. PNG rendering uses installed `rsvg-convert` or ImageMagick and fails if neither works. Direct PNG/JPEG crop is deterministic decoded-pixel crop to lossless PNG; unsupported source crops fail. Helper/set results are companion evidence only.

## Final canonical audit and revision diff

```bash
python scripts/series_tool.py validate \
  --spec /app/work/series-spec.json --assets /app/work/asset-map.json \
  --style /app/work/style-config.json --figure /app/output/actual-figure.svg \
  --report /app/work/final-validation.json

python scripts/series_tool.py diff \
  --before-spec /app/work/previous-series-spec.json --after-spec /app/work/series-spec.json \
  --before-assets /app/work/previous-asset-map.json --after-assets /app/work/asset-map.json \
  --before-style /app/work/previous-style.json --after-style /app/work/style-config.json \
  --output /app/work/revise-diff.json
```

Validation regenerates expected SVG from current spec/map/style and actual hash-locked sources, canonicalizes it, and compares the delivered SVG. It covers native/source text, paths/geometry, IDs/transforms, raster data/hashes, connectors, frames, styles, and canvas; same-count edits and undeclared labels fail. Exit 0 is success, 2 an expected validation/hash/count/editability/render/audit failure, and 3 unexpected.

Inspect actual final previews across the series for asset identity, authoritative counts, exact labels, direction/topology, glyph substitution, clipping/overflow, spacing, and consistent style. Machine pass or rendering is not scientific/visual approval.

## Compact failure matrix

| Non-ideal condition | Required handling and expected task state |
|---|---|
| Required add/replace but image tool absent, failed, or noncompliant | Record the real call/error and unmet operation; `partial` only for a real subset of contracted deliverables, otherwise `failed`; never report a deterministic stand-in as generated. |
| Object/stage count or asset authority unknown; source missing/hash mismatch | Do not guess or compose the affected science; preserve unaffected real outputs and use `partial`, or `failed` when the required series cannot be delivered. |
| Required font/glyph unavailable, text overflow, or renderer unavailable | Adjust only authorized native layout; otherwise disclose unmet readability/preview verification. A real SVG with incomplete required verification is `partial`; inability to produce required output is `failed`. |
| Raster supplied/generated under full-editability contract | Keep honest mixed evidence only if useful; affected requirement is unmet and task is `partial`/`failed` by actual delivered scope, never success. |

Deliver every requested figure/preview, reusable map/style, source/change records, full revision diff, final validation, and limitations. Existing tests are `tests/test_series_tool.py`; package examples/tests are synthetic software evidence, not scientific answers or official scores.
