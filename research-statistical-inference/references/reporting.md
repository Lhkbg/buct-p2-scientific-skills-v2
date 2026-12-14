# Numerical reporting and interpretation checklist

## Minimum report

1. State the exact estimand, outcome/predictor, independent sampling unit, pairing/blocking/clustering and data source. Identify the source by content hash and preserve the SQL text or CSV schema.
2. Report source rows, missing values by field, duplicate audit, exclusions with reasons, valid observations per group and independent analysis n. For paired/repeated analyses also report complete pairs/blocks and incomplete blocks.
3. Give group n, mean, SD, median, quartiles and range with units when meaningful. Do not report SD as SE. Keep exact machine-readable values in `result.json`; rounded prose must not hide small or large magnitudes.
4. Name the method, contrast direction, alternative, statistic, degrees of freedom where relevant, raw p-value, effect size and confidence interval. Label approximate/bootstrap intervals and their resampling unit, replicate count and seed.
5. Declare the multiplicity family, correction, family size and adjusted p-value. Do not silently add endpoints or remove unsuccessful planned tests from the family.
6. Interpret effect magnitude, interval precision, assumptions and scientific relevance soberly. A p-value is not the probability that the null is true. Statistical significance is not practical importance.
7. `p >= alpha` means the specified test did not meet that threshold; it does **not** establish equality, no effect, safety or equivalence. Equivalence needs a prespecified scientifically meaningful margin and an appropriate procedure (commonly TOST) with its own interval rule.
8. Distinguish exploratory analyses from confirmatory ones and sensitivity analyses from the primary analysis. Do not imply causation from association alone.

## CLI outputs

- `result.json`: status, source/spec hashes and lineage, all numerical results, warnings/errors, software versions and command/seed.
- `report.md`: readable descriptive and inferential evidence with units and interval definitions.
- `analysis_sample.csv`: source-row-linked rows actually used, with analysis IDs. Multiple analyses may repeat a source row intentionally.
- `excluded_rows.csv`: source row, analysis and explicit exclusion reason.
- `audit.json`: source missingness and full-row duplicate flags. IQR flags are in each group's descriptive result.

The CLI exits 0 only when every requested analysis succeeds, 2 for an expected source/spec/analysis failure with an error record, and 3 for an unexpected failure. Partial output never becomes a success claim.

## Interpretation language

Prefer: “The estimated mean A−B difference was X units (95% CI L to U), using Welch's t method with n=… independent units; the interval remains compatible with ….” Avoid: “The groups are the same” after non-significance, “the effect was proven,” or causal wording unsupported by allocation and identification assumptions.

For nonparametric tests, use the estimand actually supported by the distribution/shape context. For multi-group omnibus tests, do not say which groups differ without valid planned/adjusted contrasts. For any interval, state the confidence level and whether it is analytic, approximate or bootstrap.
