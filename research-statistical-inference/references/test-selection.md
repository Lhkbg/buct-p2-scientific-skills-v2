# Design-first test selection

This is a decision aid, not an automatic algorithm. Read the question, protocol, data dictionary and actual source before choosing. Record the estimand, outcome and predictor, independent sampling unit, pairing/blocking/clustering, intervention assignment, measurement level, units and analysis population. A row is not automatically an independent observation.

## 1. Define before looking at test p-values

- **Estimand:** population, conditions, outcome summary, contrast and time point. Examples: difference in population means at 28 days; mean within-person change; probability that a random observation in A exceeds one in B.
- **Design:** independent units, matched pairs, repeated blocks, cluster sampling, factorial allocation, weights, strata and missing-data mechanism. The supplied CLI handles independent two/multi-group, paired two-condition and complete-block repeated one-way designs. Clustered, weighted, covariate-adjusted and longitudinal designs need a suitable model elsewhere.
- **Analysis n:** count independent units and complete pairs/blocks, not merely non-missing cells. List every exclusion. Keep source query, returned rows and analysis rows linked by stable IDs.
- **Method choice:** pre-specify based on design and the estimand. Do **not** run Shapiro–Wilk or Levene and switch tests solely because a diagnostic p-value crosses 0.05. Such screening changes operating characteristics and non-rejection does not prove an assumption. Inspect distributions, residuals, variances, outliers and scientific plausibility; use sensitivity analyses when appropriate.

## 2. Common methods implemented by `scripts/infer.py`

| Structure | Explicit method | Main target / effect | Important qualifications |
|---|---|---|---|
| Two independent groups | `welch_t` | Mean difference and Hedges g | Default for mean comparison without equal-variance assumption; adequate group sizes/distribution still matter. |
| Two independent groups | `student_t` | Mean difference and Hedges g | Equal population variances assumed; use only when design/knowledge justifies this. |
| Two independent groups | `mann_whitney` | Rank-biserial correlation | Tests stochastic ordering/distribution differences; it is not automatically a median test. Shape/spread differences affect interpretation. |
| Two paired conditions | `paired_t` | Mean within-pair difference and Cohen dz | Pair differences are the analysis values; one observation per pair and condition. |
| Two paired conditions | `wilcoxon` | Matched rank-biserial correlation | Symmetry is needed for a location-shift interpretation; zero differences are omitted by the signed-rank calculation. |
| 3+ independent groups | `anova` | Omnibus F, eta squared | Equal variances and independent errors; omnibus result does not identify differing groups. |
| 3+ independent groups | `welch_anova` | Omnibus Welch F, eta squared | Accommodates unequal variances, not dependence or arbitrary distributions. |
| 3+ independent groups | `kruskal` | Omnibus H, epsilon squared | Distribution/stochastic-order comparison; not necessarily a median comparison. |
| 3+ repeated conditions | `friedman` | Omnibus Friedman chi-square, Kendall W | Complete blocks and one value per block/condition; resampling must preserve blocks. |

For two-group methods the contrast direction is printed explicitly. Independent contrasts are first group minus second; paired contrasts are second condition minus first. Check this before interpreting signs.

## 3. Diagnostics and data integrity

Inspect missingness by field/group, impossible values, mixed units, exact duplicate rows, repeated independent-unit IDs and duplicate pair/condition cells. IQR fences are screening flags, not deletion rules. Preserve zeros and valid extremes. Any exclusion requires a reason and lineage. Investigate data errors at the source rather than silently repairing them.

For a t procedure, inspect mean/variance structure and influential observations. For rank procedures, inspect ties and distribution shapes. For ANOVA, examine residual patterns and group sizes. Tiny samples may make assumptions impossible to assess and intervals unstable. Zero within/paired variance can make a t statistic undefined; the CLI fails rather than inventing a number.

## 4. Multiplicity

Declare the family before analysis: related endpoints, time points or contrasts that share a claim. Use Holm for strong family-wise error control with arbitrary dependence, Bonferroni for a simple conservative family-wise correction, or Benjamini–Hochberg for false-discovery-rate control under its assumptions. Label the planned size and planned/successful/failed membership. A correction applied to only the tests that happened to succeed is not the originally planned family. The CLI freezes all planned IDs before execution. With failed members, Bonferroni uses the planned size; Holm/BH adjusted p-values are undefined and suppressed with an explicit multiplicity error. Failed/unavailable planned analyses must always be disclosed.

For follow-up pairwise contrasts after an omnibus test, specify those contrasts as separate analyses only when their dependence structure and method are valid; do not treat an omnibus p-value as a substitute for planned contrasts. The CLI does not auto-generate post-hoc tests.

## 5. Beyond this CLI

Use a regression/ANCOVA, mixed model, GEE, survey model, survival model or other appropriate method for covariates, clustering, weights, censoring or complex designs. Use an equivalence test such as TOST with a scientifically justified margin when the claim is equivalence. Use estimation and visualization alongside, not instead of, design assessment. Seek qualified statistical review for consequential or ambiguous analyses.
