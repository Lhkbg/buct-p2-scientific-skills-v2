# {{title}}

Case: `{{case_id}}`

## Provenance

This report was generated from the preserved raw input and the explicit `plan.json`.
The cleaned-data SHA-256 is `{{cleaned_sha256}}`; the analysis-object SHA-256 is
`{{analysis_sha256}}`. Step-level input/output hashes, schemas, row changes, rules,
status and errors are in `checkpoints/`.

## Results

{{auto_summary}}

## Reproducibility boundary

Tables and figures are rendered from `analysis/analysis.json`; they are not separate
statistical recomputations. The Markdown links below are relative to this report.

- [Analysis object](analysis/analysis.json)
- [Import/query provenance](provenance/import_query.json)
- [Cleaning provenance](provenance/cleaning.json)
- [Run manifest](manifest.json)

Inspect all requested table and figure files alongside this summary. Interpret the
reported results within the recorded data semantics, analysis plan and limitations.
