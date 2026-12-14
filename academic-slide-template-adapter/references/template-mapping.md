# Real-template adaptation and review

## Inspect real inheritance first

Inspect both the actual starting deck and actual template before mapping. Record their SHA-256 hashes. Inspection includes slide size, masters, layout names/IDs/parts, placeholders/types/geometry, theme major/minor fonts/colors, each slide's layout relationship, native objects, notes, picture relationships, and image hashes. Do not substitute a screenshot or newly created default theme for the supplied template. The current implementation targets ordinary transitional OOXML PPTX packages; encrypted, strict-namespace, malformed, or otherwise unreadable packages fail rather than receiving a compatibility claim.

## Tiered adaptation paths

### Same-master

When exact master/layout/theme part signatures match, edit the source package in place at OPC level (with optional python-pptx native text/picture edits). Existing charts/OLE/groups and other relationships are not cloned or discarded on this path. Only mapped layout relationships, typography, placeholder geometry, figure geometry, and clearly tagged footer/page-number objects may change. Source use of the reserved names `adapter-footer` or `adapter-page-number` fails to avoid misclassifying scientific objects.

### Cross-master simple-native

Different masters/layouts/themes are now supported for slides consisting of native text shapes, embedded pictures, and native tables. The output starts as the **actual template package**, not the source package. Template exemplar slides and their presentation references are removed; every source slide is added once in original order on its selected real template layout. Source masters/themes are never substituted for or merged into the supplied template.

- **Text:** native text XML and stable shape IDs are retained. Only explicitly declared run typography may change. Scientific strings, table cell text, object order, and native notes text must compare exactly after adaptation.
- **Pictures:** each internal image part is copied byte-for-byte to a new media part, assigned a new internal relationship, and source/output SHA-256 values are recorded. External hyperlinks on native text are remapped as external relationships. Linked/missing pictures are unsupported.
- **Tables:** only native DrawingML tables are supported. Frame geometry, grid widths, and row heights receive the same uniform geometric transform; cell text and table structure remain native and editable.
- **Placeholders:** compatible real target placeholders are matched by type and index, preferring exact index. Title/center-title and body/object compatibility groups are explicit. With `inherit_placeholder_geometry`, target layout geometry is used and bounded to the template canvas. If no compatible target exists, the source placeholder marker is removed and explicit transformed geometry retained; the record says `detached_explicit_geometry`. This is deliberate no-fake-inheritance behavior.
- **Notes:** source notes-slide XML is copied byte-for-byte. Its slide relationship targets the new slide and its notes-master relationship targets the actual template notes master. Notes containing unsupported objects/relationships fail. A native-notes source with a template lacking a notes master fails precisely rather than importing a source theme.
- **Slide size/aspect:** output size is exactly template size. Non-placeholder objects use centered uniform `contain` geometry (`scale=min(template_width/source_width, template_height/source_height)`). This does **not** globally scale fonts. Original figures are aspect-fitted inside their resulting boxes.
- **Evidence:** every slide's supplied evidence entries are carried to `evidence_map.json` and echoed in final validation. The adapter never invents citations or scientific support.

### Precise complex-object non-trigger/failure

Cross-master cloning is **not** claimed for charts, OLE, groups, SmartArt/diagrams, audio/video/media, linked pictures, animations/timing/transitions/controls, non-text autoshapes, image-filled text/tables, unsupported notes objects, or unrecognized relationships. The affected deck exits 2 before emitting an output PPTX. `unsupported_inventory.json` lists each slide, shape ID/name or relationship ID/type/target and reason. The failure result retains known `case_id`. This does not disable the simple-native path or same-master preservation path.

## Commands and actual final paths

```bash
python scripts/adapter.py inspect --deck /app/work/template.pptx --report /app/work/template-inspection.json
python scripts/adapter.py inspect --deck /app/work/starting.pptx --report /app/work/starting-inspection.json
python scripts/adapter.py apply --template /app/work/template.pptx \
  --starting-deck /app/work/starting.pptx --map /app/work/template_map.json \
  --case /input/case.json --output-dir /app/output --render
python scripts/adapter.py validate --template /app/work/template.pptx \
  --starting-deck /app/work/starting.pptx --map /app/work/template_map.json \
  --output "/app/output/nested/delivery/final adapted.pptx" \
  --report /app/work/final-validation.json --render-dir /app/work/final-render
```

`--backend auto` prefers python-pptx for same-master native text/picture edits and uses scoped OOXML for exact layout relationships. The standalone OOXML fallback performs those same-master operations. Real cross-master transplantation always uses the tested scoped OOXML implementation. Explicit `--backend python-pptx` is rejected for cross-master instead of silently changing backends. LibreOffice and `pdftoppm` perform actual rendering; PyMuPDF is not a dependency.

Use `assets/template_map.example.json` and `assets/case.example.json` only as explicitly synthetic text templates. Replace hashes, every layout/evidence record, case ID, contract fields, paths, footer, and style with actual values. A dynamic `pptx` field `path` or `--output-name` selects a nested output filename. Result artifact values and dynamic artifact fields use relative paths below the output directory; sources are recorded by name and hash rather than nonportable absolute artifact links. Unknown required dynamic fields stay null and make the result partial. Failed runs retain all discovered dynamic fields and the exact known case ID.

## Overflow, validation, and render rules

`title_style` and `body_style` accept `font`, `font_size`, `min_font_size`, and `color`. `fit_figures` and `inherit_placeholder_geometry` default true. Footer/page-number shapes are named `adapter-footer` and `adapter-page-number`. Text overflow uses deterministic line/height estimates as a guard. Body text can step down no lower than its declared minimum (normally 16 pt or higher); titles are not indiscriminately shrunk. Unresolved overflow fails and requests a rewrite, larger region, or better layout. The final validator reruns overflow checks against the actual output rather than trusting only build-time measurements.

Validation compares every non-generated scientific shape's ID/name/type/order/text, native table text, picture identity and original media SHA-256, notes presence/text, and cross-master notes XML hash. It checks page count, complete evidence mapping, exact template master/layout/theme part hashes, each selected layout and master/theme relationship, template slide size/aspect, generated footer/page numbers, object bounds, image aspect ratio, and final overflow. Requested rendering must produce a nonempty PDF and one valid PNG per slide, with dimensions and hashes recorded. Final-image substitution therefore fails even if replacement pixels have the same dimensions.

No automated result certifies scientific accuracy or replaces visual inspection. Inspect **every** emitted render for font substitution, missing glyphs, clipping, overlaps, contrast, footer/page-number placement, template appearance, table fidelity, and figure fidelity. Revalidate the actual final nested/renamed artifact after any copy and keep validation artifacts outside the Skill.
