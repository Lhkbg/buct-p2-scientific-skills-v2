# Source-first paper-to-slide workflow

## Authority and narrative

Read the actual PDF/source before authoring. `deck.py extract` creates page-indexed text only; it does not summarize or invent a narrative. Pages below the readable-character threshold are explicitly marked low-text/scanned and produce a `partial` result rather than silent success. `--ocr` attempts local Tesseract OCR and records unavailability/insufficiency honestly. Never author from an unread page; obtain verified OCR or original-page evidence. Read tables, captions, equations, units, replicate structure, qualifiers, limitations, and surrounding prose. Record source SHA-256. The audience, time, and requested slide count govern selection. If they conflict with source coverage, report the conflict rather than padding or dropping qualifiers.

Build the argument as **role → claim → evidence → assets → notes**, not paragraph slices. Titles state a supported assertion (not merely “Results”). Each evidence record carries source ID, paper page and/or section, figure/table/locator, original wording and/or exact data. Preserve units, signs, uncertainty, sample definitions, and limitations. Quantitative figures are copied or source-page cropped; never generatively redrawn. Literal equation text remains editable but is not claimed to be native OMML; use an original source crop when exact mathematical layout matters.

## Mapper and Formulizer responsibilities

The **Mapper** links every figure/table to its source evidence ID, checks the image hash and original caption/labels/units, and uses aspect-preserving contain fitting. It does not beautify data or infer missing values. For multi-panel figures, retain panel labels and cite the exact panel. Tables can be recreated natively only by literal transcription; otherwise use a source crop and disclose raster editability.

The **Formulizer** checks symbols, subscripts, superscripts, Greek letters, operators, equation numbers, and surrounding definitions against the source. No LaTeX-to-image regeneration is treated as preservation. A literal editable text equation is marked as such; a source crop preserves appearance but is not editable mathematics.

Speaker notes are written into actual PowerPoint notes parts. Notes explain why the slide follows the previous one, how to verbalize the evidence, and caveats; they must not merely duplicate visible text. `Evidence mapping:` in notes is intentional provenance, not a separate-file fallback.

## Deterministic commands

```bash
python scripts/deck.py extract --paper /app/work/paper.pdf --output-dir /app/work/source
python scripts/deck.py crop --paper /app/work/paper.pdf --page 4 \
  --bbox 0.08 0.12 0.84 0.42 --dpi 220 --output /app/work/fig2-original.png
python scripts/deck.py build --spec /app/work/deck_spec.json \
  --asset-root /app/work --output-dir /app/output --render
python scripts/deck.py validate --deck /app/output/academic-slides.pptx \
  --spec /app/work/deck_spec.json --report /app/work/final-validation.json \
  --render-dir /app/work/final-render
python scripts/deck.py inspect --deck /app/output/academic-slides.pptx \
  --report /app/work/deck-inspection.json
```

`--backend auto` prefers python-pptx. The limited OOXML fallback creates editable text/tables, inserts original PNG/JPEG figures, and writes actual notes; it refuses external template/starting-deck adoption rather than ignoring the template. Force `--backend python-pptx` when that path is required. The fallback is not a general PowerPoint implementation.

Build outputs: `academic-slides.pptx`, resolved deck spec, evidence map, source/change records, validation, helper result, and with `--render` an actual `rendered/preview.pdf` plus per-slide PNGs. Inspect the renders visually for clipping, glyphs, overlaps, figure fidelity, and narrative readability; helper rendering does not certify scientific accuracy. Exit 0 is success, 2 is expected input/evidence/render failure, and 3 is unexpected.

## Deck-spec essentials

Use `assets/deck_spec.example.json` as a text template, not as an answer. Replace its synthetic source, hash, claims, wording, data, assets, and notes. `slide_count` must equal the slides array. `time_minutes`, `audience`, unique slide/evidence IDs, roles, claim, page-level evidence, and notes are required. Numeric tokens in titles, bullets, native table cells, equations, and captions must match complete evidence tokens by numeric value, unit, and evidence context or appear in an explicit `allowed_numbers` list for structural numbers. Longer-number substrings and unit changes do not count. Unsupported numbers fail the build.

Optional geometry fields are `title_bbox`, `body_bbox`, and per-asset `bbox`, all `[x,y,width,height]` inches. Figure `evidence_ids` are mandatory. Tables use literal `rows`; equations use literal `text`. `template` selects a real PPTX master; `starting_deck` uses the actual starting deck and requires `starting_deck_mode: replace|append`. Do not use both unless intentionally supplying a starting deck. Append validation requires evidence notes on new slides only and semantically preserves all legacy objects, notes, layouts, frameworks, and image bytes.

Final validation compares actual PPTX visible text, footer, notes, native table rows/cells, literal equations, captions, unexpected objects, and embedded image hashes to the current spec and source files. Use `--asset-root` when validating from a different report location. Post-build scientific changes therefore fail even if geometry and notes remain plausible.

`--case case.json` accepts field-list, mapping, and JSON-Schema-like current output contracts. Contract roles/paths and `--output-name` permit exact portable nested filenames. Artifact references remain relative to the run output directory, final nested outputs are revalidated, and `contract_validation.json` records field/reference checks. Known case IDs are retained in early and failed results.

The task runtime must merge helper outputs into the **current** output contract, retain exact case ID, and provide honest status/uncertainty/errors. Validation artifacts and test decks never belong inside this Skill.
