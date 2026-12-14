# Reproducible export, font and inspection protocol

## Deterministic workflow

1. Freeze the source and spec; record SHA-256 hashes, SQL text/table, source rows and wide-to-long mapping.
2. Use `scripts/plot.py` with an empty output directory. The same input/spec and installed library versions produce deterministic labels and exports. PDF/SVG timestamps and SVG hash salt are fixed; no random jitter or network resource is used. Boxplot points use deterministic spacing.
3. The script always requests actual `figure.pdf`, `figure.svg` and `figure.png`. PDF/SVG contain vector primitives; SVG text remains text (`svg.fonttype=none`) rather than a raster wrapped in a vector container. PNG is a preview, not the editable master.
4. Inspect the actual PNG visually after creation (available image-reading tool, not only a successful exit code). Check clipping, overlap, font glyphs, marker/linestyle separation, panel labels, legend sample sizes, censoring marks, uncertainty and axis scales. Revise the spec and rerender if needed.
5. Rerun `validation.json` checks on actual outputs and verify every `result.json` artifact reference exists. Helper artifact and validation paths are run-relative so the output directory can move. Technical checks cannot certify scientific meaning, final accessibility or journal compliance.

## Reviewed custom Matplotlib scripts

When a scientifically required chart is outside the five CLI types, do not force it into an unsuitable supported type. Create and review a deterministic task-specific script under `/app/work` (or disclose why another available renderer is needed). Before delivery, require all of the following:

1. Read-only input, `keep_default_na=False`/`na_filter=False` for CSV, explicitly declared missing tokens, raw-value source rows and an exclusion/censoring ledger. Zero stays observed.
2. Source/spec/query hashes, exact command, seed, library versions and the custom script's SHA-256. Save a data-to-encoding map with actual panel/group/censored counts and clearly scoped legend counts.
3. Scientific labels, units, scales, uncertainty definitions, a factual caption and limitations. No generative replacement of quantitative evidence.
4. Real PDF/SVG vector masters and PNG preview when those formats are required. Keep SVG text editable where applicable; do not call raster wrapped in PDF/SVG editable vector.
5. Actual file/hash/header/EOF/SVG-vector/text/PNG-decode checks, relative existing result references, and visual inspection of the final PNG for clipping, glyphs, legend counts and scientific encoding. Record unperformed or infeasible checks as unknown/null, never as passes.

The custom script is a reviewed extension, not a `plot.py` CLI result. Preserve its code and provenance beside the task outputs and rerun all final checks after copying or renaming.

## Metadata checks performed

- Nonempty PDF/SVG/PNG and SHA-256/byte counts.
- PDF header and trailing EOF marker.
- SVG XML parsing, at least one vector primitive, no embedded raster image and text elements retained.
- PNG decode, finite pixels and dimensions.
- Zero-valued observed y rows retained, exclusion ledger count, zero bar baseline policy and absence of dual axes.

The script does not parse every possible PDF object or claim full preflight compliance. External publisher checks may still be needed for page size, fonts, color profile, resolution and ink coverage.

## Chinese and fallback fonts

The script detects CJK characters in the spec and plotted category labels. It tries installed Noto/Source Han/WenQuanYi/YaHei/SimHei/Unicode candidates and verifies glyph coverage with FreeType before export. `validation.json` records the selected font, path and attempts. If no installed font covers the characters, it exits nonzero rather than accepting missing-glyph boxes. Inspect the PNG anyway: glyph presence does not guarantee good layout.

No font is downloaded. On another machine, install a licensed CJK font through the environment's normal process or change the spec's text. Font paths and available fallbacks are machine-specific and recorded, not assumed.

## Failure behavior and outputs

Expected source, spec, numeric/date, censoring, font, rendering, export or validation failures produce an error `result.json`, stderr message and exit 2; unexpected failures exit 3. Partial exports are never labeled successful. Use a new output directory or `--overwrite` only for generated artifacts. Inputs are never edited and SQLite is opened read-only.

Successful outputs:

- `figure.pdf`, `figure.svg`: editable vector masters; `figure.png`: raster preview.
- `plot_data.csv`: source-row-linked values/statuses actually plotted or marked, including thresholds.
- `excluded_rows.csv`: explicit exclusion ledger.
- `caption.md`: generated factual caption, with synthetic label when declared.
- `mapping.json`: data-to-encoding mapping, n, scales, transformations, lineage, command template and versions.
- `validation.json`: artifact metadata, font record and technical assertions.
- `result.json`: honest status, artifact references, row counts, errors/limitations.

Example:

```bash
python scripts/plot.py \
  --input assets/synthetic_measurements.csv \
  --spec assets/plot-spec.example.json \
  --output-dir /app/work/synthetic_figure
```

For the required runtime deliverable, copy/verify final artifacts under `/app/output` and inspect the preview there.
