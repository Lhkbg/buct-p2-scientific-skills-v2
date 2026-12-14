# Plan/specification reference

`run_pipeline.py` accepts one explicit UTF-8 JSON plan. The plan is hashed and copied to
`plan.json` in the run. Change a plan by starting a **new run**, never by mutating a
completed run. All dataset-specific names below are examples, not built-in assumptions.

## Minimal shape

Required top-level keys: `plan_version: "1.0"`, `analysis_id`, `case_id`, `input`,
`alignment`, `data_dictionary`, `cleaning`, `analyses`, and `report`. `tables` and
`figures` may be empty lists but should be supplied for an end-to-end analysis. IDs must
start with a letter and contain only letters, digits, underscore, dot or hyphen.

Input and report-template paths are resolved relative to the plan file unless absolute.
Artifact outputs must be relative paths without `..`.

## Input and provenance

CSV:

```json
{"id":"source", "path":"observations.csv", "format":"csv",
 "encoding":"utf-8", "delimiter":","}
```

SQLite (either `query` or `table`):

```json
{"id":"source", "path":"observations.sqlite", "format":"sqlite",
 "query":"SELECT sample, group_name, value FROM observations"}
```

Only one read-only `SELECT`/`WITH` statement is accepted. The source is copied byte for
byte into `raw/` before parsing. SQLite queries run against the raw copy opened read-only.
`provenance/import_query.json` records the original path/hash, copy path, read options or
resolved query/query hash, SQLite version, rows and columns. A resume uses preserved raw
bytes, so a changed or vanished original cannot silently alter a run.

CSV fields initially remain strings. Numeric conversion is an explicit, logged cleaning
rule; blanks are not silently interpreted as zero. Analysis reads preserve literal strings
such as `NA`/`null`; only true nulls and blank strings are treated as missing by the
numeric/grouping primitives. Domain-specific missing codes must be handled explicitly.

## Alignment and data dictionary

`alignment.columns` maps **source name to canonical name**. `required` lists canonical
fields that must exist after renaming. `drop_unmapped` defaults to false. Unmapped fields
are retained, and undocumented output fields are listed in the alignment checkpoint.

`data_dictionary` is keyed by canonical field. Record at least `type`, `role`, and
`description`; add `unit`, valid values/range, missing-code meanings, replicate structure,
and source location when relevant. The dictionary is documentation: the pipeline does not
invent units, identifiers, or causal roles and does not enforce prose constraints.

Example canonicalization for UCI-style files:

| Data style | Typical alignment and analysis |
|---|---|
| Iris | Map sepal/petal headings and species; use `describe`, `group_summary` by species, `correlation`, or `histogram`. A two-group Welch test requires a declared two-group extract; three groups produce summaries without pairwise tests. |
| Wine | Map cultivar/class and chemical measurements; use grouped summaries and correlations. Do not call observational class differences treatment effects. |
| Concrete | Map the long mixture/age/strength headings to concise canonical names, record MPa and ingredient units from the source dictionary, then use `describe`, `correlation`, and full-rank `linear_regression` with age plus selected numeric predictors. OLS is associational unless the design supports more. |

The same operations apply when these complete tables are stored in SQLite; select fields
explicitly and preserve the query in the plan.

## Cleaning rules

Rules run in array order. Every rule is recorded with before/after rows and detailed counts
in `provenance/cleaning.json`.

- `trim`: `{"id":"trim_id", "action":"trim", "columns":["id"]}` strips surrounding
  whitespace and reports changed values.
- `to_numeric`: `columns` plus `on_invalid`. Default `"error"` fails on nonblank invalid
  values and reports examples. `"coerce"` converts invalid values to missing and logs the
  count. Empty strings become missing.
- `drop_missing`: drops rows with blank/missing values in any listed `columns` and logs the
  number. This is complete-case filtering, not imputation.
- `drop_duplicates`: keeps the first exact duplicate. Optional `columns` defines the key;
  omitted columns mean the whole row. The key choice must be scientifically justified.
- `range_filter`: `column`, optional inclusive `min`/`max`, and `keep_missing` (default
  true). Non-numeric/missing entries cannot be dropped by an implicit range decision when
  `keep_missing` is true. Invalid non-numeric entries should first be handled explicitly.

No rule imputes values, winsorizes outliers, or removes rows without a corresponding log.

## Analysis operations

All analyses operate on `data/cleaned.csv` and are serialized **once**, in analysis array
order, to `analysis/analysis.json`. Nonfinite estimates become JSON null and should be
explained rather than replaced. Numeric analyses reject nonnumeric nonmissing values.

- `describe`: `columns`; n, excluded missing, mean, sample SD/SE, minimum, quartiles,
  median and maximum. A t-based population `mean_ci95` is emitted **only** with explicit
  `"mean_ci": true` (default false). Descriptive-only output contains no CI key/value.
- `group_summary`: `group_by`, `columns`, optional `group_order`, `mean_ci` (default false)
  and `welch` (default false). Group summaries include n, mean, sample SD/SE and median;
  observed-group population mean CIs appear only when `mean_ci` is explicitly true.
  Welch output requires both `"welch": true` and a nonempty explicit `estimand`, and is
  valid only for exactly two groups. It then yields mean difference A−B, Welch t/df/two-sided
  p, difference CI and Hedges g. Without that opt-in, `welch_tests` is empty and no Welch
  table may be requested. More than two groups never acquire automatic pairwise tests.
- `correlation`: `columns`, `method` (`pearson` default or `spearman`), `min_periods`
  (default 3). Stores the matrix and every pairwise complete n.
- `histogram`: `columns`, `bins` (integer or explicit numeric edges accepted by NumPy).
  Stores bin edges/counts and missing counts; plotting does not recompute a histogram.
- `linear_regression`: numeric `outcome`, numeric `predictors`. Uses an intercept and OLS;
  stores source/complete/excluded n, rank, coefficients, SE, t, two-sided p, 95% CI, R²,
  adjusted R², residual standard error and residual df. Fails when n is insufficient or
  the design is rank deficient. It does not perform categorical encoding or diagnostics.
- `frequency`: categorical `columns`; stores sorted category counts and proportions, with
  a `<MISSING>` category when needed.

Analyses that use complete cases record exclusions. p-values are unadjusted unless the
user performs an explicitly justified multiplicity procedure outside these primitives.
Confidence intervals and tests rely on assumptions; neither p-values nor R² demonstrate
causation or practical importance.

## Tables, figures and narrative lineage

Each table/figure spec has unique `id`, source `analysis` ID, `kind`, and `output`.

Table kinds: `describe`, `group_summary`, `welch_tests`, `correlation`,
`regression_coefficients`, `frequency`. Table outputs should end in `.csv`.

Figure kinds and their requirements:

- `group_means`: source `group_summary`, `column`; optional `title`, `ylabel`, `width`,
  `height`. With default descriptive settings it draws observed means without inferential
  error bars. Only explicit `mean_ci: true` adds stored observed-group mean 95% CI bars;
  these are not CIs for a difference. Titles must not claim CIs when none were requested.
- `correlation_heatmap`: source `correlation`; optional title/size. Cell annotations and
  colors both come from the stored matrix; unavailable estimates show `NA`.
- `histogram`: source `histogram`, `column`; optional `title`, `xlabel`, `width`, `height`.
  Uses stored edges/counts.

Figure outputs must be PNG. They are rendered with a fixed noninteractive backend and
deterministic settings. No image is a substitute for residual/assessment plots that a
particular scientific design may require.

`report.template` points to a UTF-8 Markdown template and `report.title` sets its title.
Supported placeholders are `{{title}}`, `{{case_id}}`, `{{auto_summary}}`,
`{{analysis_sha256}}`, `{{cleaned_sha256}}`, and exact paths into the serialized object,
for example:

```text
{{analysis.analyses.descriptives.results.response.mean}}
```

An unknown path fails report generation. Automatic narrative numbers, tables, plotted
values and figure annotations all read `analysis/analysis.json`; none independently
recompute estimates from the cleaned data. Descriptive-only automatic narrative and
warnings omit Welch/p-value/CI language and values; requested inference remains explicit
in the analysis plan and narrative. Narrative prose still requires scientific review,
especially design limitations and assumptions.
