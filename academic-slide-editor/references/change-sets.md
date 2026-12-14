# Scoped academic slide editing

## Localize before changing

Inspect the actual base deck and record its SHA-256. Address every operation by 1-based slide number plus native `shape_id`; names alone are not stable enough. `replace_text` requires exact full-shape `expected_text`, so stale or ambiguous targets fail rather than editing a nearby object. The implementation makes a minimal character-range splice in existing OOXML runs, retaining unaffected runs and run properties (including emphasis, symbol fonts, baseline shifts, and hyperlinks). It does not replace a whole text frame. Paragraph/line-break restructuring is rejected rather than silently losing formatting. Inspect object type, text, geometry, placeholder, image hash, layout, and native notes before writing the change set.

Only requested slides/objects may change. Unspecified slides and all master/layout/theme parts are hash-checked. The editor does not reflow a whole deck, restyle unrelated content, or rebuild quantitative figures. Every figure insertion/replacement uses original source pixels, aspect-preserving contain fitting, and a package-level `descr` evidence link plus resolved change record. Figure evidence needs page/section and original wording/data/figure/table. The visible slide is not cluttered with a fabricated citation.

## Commands

```bash
python scripts/editor.py inspect --deck /app/work/base.pptx --report /app/work/base-inspection.json
python scripts/editor.py apply --base /app/work/base.pptx \
  --change-set /app/work/change_set.json --asset-root /app/work \
  --output-dir /app/output --render
python scripts/editor.py validate --base /app/work/base.pptx \
  --edited /app/output/base.v001.pptx --change-set /app/work/change_set.json \
  --report /app/work/final-edit-validation.json --render-dir /app/work/final-render
python scripts/editor.py rollback --record /app/output/change_record.v001.json \
  --to-version 0 --output-dir /app/work/rollback
```

`apply` writes immutable snapshots under `versions/`, a versioned PPTX, exact operation/change record, per-slide shape/text/image/notes diff, validation, and helper result. Existing v000 must match the supplied base. Version records contain run-relative snapshot paths, SHA-256 hashes, and a record-relative run-root reference, so moving the whole output directory does not break rollback. Rollback copies a hash-verified recorded snapshot; it does not attempt to inverse-edit scientific content. The CLI refuses input overwrite and duplicate rollback outputs.

`--backend auto` prefers python-pptx. The standalone OOXML fallback supports exact text replacement, text insertion, move/resize, deletion, PNG/JPEG insertion/replacement, and appending/replacing notes only when a native notes part already exists. It fails loudly rather than claiming to create a missing notes master. python-pptx can create native notes through the notes API. No path claims that a sidecar text file is embedded notes.

## Change-set operations

Use `assets/change_set.example.json` as an explicitly synthetic text template. Replace its base hash, targets, expected text, image, and evidence. Supported `op` values:

- `replace_text`: `slide`, `shape_id`, `expected_text`, `new_text`.
- `insert_text`: `slide`, `bbox`, `text`, optional `font_size`, `name`.
- `move_resize`: `slide`, `shape_id`, `bbox`; defaults to aspect preservation.
- `delete_shape`: `slide`, `shape_id`, optional exact `expected_text` guard.
- `insert_figure`: `slide`, `bbox`, original `path`, `evidence`, optional alt text.
- `replace_figure`: `slide`, `shape_id`, original `path`, `evidence`; target must be a picture.
- `add_notes`: `slide`, `text`, optional `append` (default true).

All bounding boxes are `[x,y,width,height]` inches. Validation constructs the expected final state operation by operation: exact target text and native notes, exact target image SHA-256/evidence/bounds, authorized inserted/deleted/changed shape IDs, unchanged non-target shape XML and relationships, slide framework, layout/master/theme, and real PDF/PNG rendering when requested. Wrong pre-existing notes, an image/evidence link on the wrong shape, an extra deletion/change on a targeted slide, or post-build target tampering fails. Inspect the rendered changed pages and compare with adjacent pages. Technical validation cannot certify scientific wording or source interpretation.

`--case case.json` accepts field-list, mapping, and JSON-Schema-like dynamic output contracts. Role/path mappings and `--output-name` support exact portable nested output filenames; artifact references stay run-relative and are resolved/revalidated on the final file. Known case IDs survive early and failed apply results.

The runtime agent must merge the helper result into the current output contract, preserve exact case ID, and distinguish missing input, inability to judge, and execution failure. Validation artifacts never belong in the Skill.
