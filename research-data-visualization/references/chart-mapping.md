# Honest chart and encoding selection

Start with the data structure and analytical purpose, not a preferred chart. Read the dictionary, units, measurement limits, replicate structure, censoring flags and source query. Record what each row and independent unit represent.

| Purpose / structure | Useful encoding | Cautions |
|---|---|---|
| Two numeric variables, relationship or anomaly inspection | Scatter: x/y position; redundant color + marker for group | Show uncertainty when supplied and defined; do not imply causation or add an unjustified trend. |
| Ordered numeric/date x, repeated trajectory | Line + points, grouped by redundant color/marker/linestyle | Sort within group; lines are inappropriate for unrelated categories or across missing/censored intervals. |
| Category comparison with a quantitative summary | Zero-baseline bar, grouped with color + hatch; show n and defined error | Bars encode length from zero. Means need dispersion/CI and enough replication; counts need a clear denominator. |
| Distribution across categories | Boxplot plus actual points | Show n; boxplot quartiles can hide multimodality and tiny-n instability. Censored values are not exact observations. |
| One numeric distribution | Histogram with outlined, redundant group styles | State bin count/boundaries and sample size; bin choices affect appearance. Avoid stacked opacity that becomes unreadable. |
| Several outcomes, units or scales | Aligned, clearly labeled small multiples | Prefer panels to dual axes. Shared scales aid comparison; independent scales must be explicit. |

## Data shape

- **Long:** map existing columns to x, y, group, panel and uncertainty. Stable row IDs preserve source lineage.
- **Wide:** explicitly list value columns and melt to named condition/value fields. Retain all ID columns. Verify row multiplication is exactly expected. Do not guess which columns are measures from dtype alone.
- **Mixed fields:** numeric parsing accepts finite decimal/scientific values. Unexpected text is an error, not missing. Dates require an explicit `date_fields` declaration and strict parsing. Time zones are removed only after successful pandas parsing; disclose this if scientifically relevant and normalize time zones upstream when needed.
- **Categories:** declare category and group order when order matters. The CLI rejects unlisted or absent requested labels rather than silently losing a group.

## Missing, zero and censored values

These are different states:

- Numeric zero is an observed value and remains plotted. It is invalid on a log scale; the CLI fails instead of dropping it.
- Only declared `missing_tokens` (explicit default `["", "NA", "ND", "<LOD"]`) and rows explicitly flagged missing go to `excluded_rows.csv` with raw literals and source-row reasons. CSV uses `keep_default_na=False`/`na_filter=False`; pandas never supplies an implicit NA vocabulary. Missing values are not zero and are not imputed.
- Strings such as `<0.5` and `>20` are parsed as left/right-censored **thresholds**, with status retained. For scatter/line, open downward/upward triangles mark the threshold. They are not connected as exact observations or included in bar/box/histogram summaries. An external status field can provide the same distinction and conflicts are errors.
- Detection-limit substitution, imputation and survival/censoring models are separate analytical decisions. Do not hide them in a plotting script.

## Labels, uncertainty and accessibility

Every axis needs a quantity and explicit unit (`unitless` is acceptable). Legends and panel titles show observed n; censored counts are separate. Shared CLI legend counts are labeled `overall` across panels, while panel titles and mapping rows are panel-specific. Define SD, SE, CI and multiplier in prose, not merely “error bars.” State transformations and whether they affect axis display or source values. The CLI changes only axis scale; values in `plot_data.csv` stay unchanged.

Use the Okabe–Ito color sequence with marker, linestyle or hatch redundancy, dark edges and adequate size. Do not rely on red/green alone. Keep text concise and readable. Technical export checks do not establish WCAG compliance or scientific adequacy.

## Avoid misleading choices

No truncated bar baseline, log bars, 3-D/area distortion, decorative area encoding or dual y-axes. Use panels for different units. Do not generatively redraw quantitative evidence. Do not overplot a smooth model or causal arrow unless separately justified and reproducibly computed. A figure caption should state what was actually drawn, exclusions, censoring, n, uncertainty, scales, panels and limitations.
