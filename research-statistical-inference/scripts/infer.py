#!/usr/bin/env python3
"""Deterministic, design-first inference for CSV or read-only SQLite sources.

The specification chooses the method; this program never switches tests because of
Shapiro/Levene (or any other diagnostic) p-values. See assets/analysis-spec.example.json.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import platform
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import numpy as np
import pandas as pd
import scipy
from scipy import stats

VERSION = "1.1.0"
METHODS = {
    "welch_t", "student_t", "mann_whitney", "paired_t", "wilcoxon",
    "anova", "welch_anova", "kruskal", "friedman",
}
CORRECTIONS = {"none", "holm", "bonferroni", "bh"}
GENERATED = {"result.json", "report.md", "analysis_sample.csv", "excluded_rows.csv", "audit.json"}


class AnalysisError(Exception):
    pass


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def clean(value):
    """Convert numpy/pandas values to strict JSON values; reject NaN/Infinity."""
    if isinstance(value, dict):
        return {str(k): clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        if not math.isfinite(float(value)):
            return None
        return float(value)
    if isinstance(value, (np.bool_,)):
        return bool(value)
    if value is pd.NA or value is pd.NaT:
        return None
    return value


def dump(path: Path, value) -> None:
    path.write_text(json.dumps(clean(value), ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def fmt(x) -> str:
    if x is None or (isinstance(x, float) and not math.isfinite(x)):
        return "not estimable"
    if isinstance(x, (float, np.floating)):
        return format(float(x), ".12g")
    return str(x)


def load_spec(path: Path) -> dict:
    try:
        spec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as e:
        raise AnalysisError(f"Cannot read valid UTF-8 JSON spec: {e}") from e
    if not isinstance(spec, dict):
        raise AnalysisError("Spec must be a JSON object")
    if spec.get("analyses") is None:
        spec["analyses"] = [{k: v for k, v in spec.items() if k not in {"correction", "bootstrap", "seed"}}]
    if not isinstance(spec["analyses"], list) or not spec["analyses"]:
        raise AnalysisError("analyses must be a non-empty list")
    correction = spec.get("correction", "none")
    if correction not in CORRECTIONS:
        raise AnalysisError(f"correction must be one of {sorted(CORRECTIONS)}")
    ids = [a.get("id") for a in spec["analyses"]]
    if any(not isinstance(x, str) or not x for x in ids) or len(set(ids)) != len(ids):
        raise AnalysisError("Every analysis needs a unique non-empty string id")
    # No pandas NA vocabulary is applied implicitly. These defaults are explicit,
    # recorded in lineage/audit, and may be replaced by the task data dictionary.
    spec.setdefault("missing_tokens", ["", "NA", "ND", "<LOD"])
    tokens = spec["missing_tokens"]
    if not isinstance(tokens, list) or any(not isinstance(x, str) for x in tokens):
        raise AnalysisError("missing_tokens must be an array of literal strings")
    if len(set(tokens)) != len(tokens):
        raise AnalysisError("missing_tokens must not contain duplicates")
    return spec


def load_data(path: Path, spec: dict):
    if not path.is_file():
        raise AnalysisError(f"Input does not exist or is not a file: {path}")
    lineage = {"input_path": str(path.resolve()), "input_bytes": path.stat().st_size, "input_sha256": sha256(path)}
    suffix = path.suffix.lower()
    try:
        if suffix == ".csv":
            df = pd.read_csv(path, dtype=str, keep_default_na=False, na_filter=False)
            lineage.update({"source_type": "csv", "query": None})
        elif suffix in {".sqlite", ".sqlite3", ".db"}:
            uri = "file:" + quote(str(path.resolve()), safe="/") + "?mode=ro"
            con = sqlite3.connect(uri, uri=True)
            try:
                query = spec.get("query")
                table = spec.get("table")
                if bool(query) == bool(table):
                    raise AnalysisError("SQLite requires exactly one of query or table")
                if table:
                    if not isinstance(table, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
                        raise AnalysisError("table must be a simple SQL identifier")
                    query = f'SELECT * FROM "{table}"'
                if not isinstance(query, str) or not re.match(r"^\s*(SELECT|WITH)\b", query, re.I):
                    raise AnalysisError("Only a SELECT or WITH query is accepted")
                lineage.update({"source_type": "sqlite_read_only", "query": query, "table": table})
                df = pd.read_sql_query(query, con)
            finally:
                con.close()
        else:
            raise AnalysisError("Input extension must be .csv, .sqlite, .sqlite3, or .db")
    except AnalysisError:
        raise
    except (pd.errors.ParserError, UnicodeError, sqlite3.Error, OSError, ValueError) as e:
        raise AnalysisError(f"Source read/query failed; no inference was performed: {type(e).__name__}: {e}") from e
    if df.empty:
        raise AnalysisError("Source returned zero rows")
    if df.columns.duplicated().any():
        raise AnalysisError("Source has duplicate column names")
    df = df.copy()
    df.insert(0, "source_row", np.arange(1, len(df) + 1))
    lineage["returned_rows"] = len(df)
    lineage["returned_columns"] = [c for c in df.columns if c != "source_row"]
    lineage["missing_tokens"] = list(spec["missing_tokens"])
    lineage["csv_na_policy"] = "keep_default_na=False, na_filter=False; only declared literal tokens are missing"
    return df, lineage


def declared_missing(series: pd.Series, tokens: list[str]) -> pd.Series:
    """Match declared literals after surrounding-whitespace trimming; preserve the source series."""
    if not isinstance(series, pd.Series):
        raise TypeError("declared_missing expects a Series")
    text = series.astype("string")
    stripped = text.str.strip()
    return series.isna() | stripped.isin(tokens)


def numeric_column(df: pd.DataFrame, name: str, missing_tokens: list[str]) -> pd.Series:
    if name not in df:
        raise AnalysisError(f"Required field is absent: {name}")
    original = df[name]
    missing = declared_missing(original, missing_tokens)
    converted = pd.to_numeric(original.mask(missing), errors="coerce")
    bad = ~missing & converted.isna()
    if bad.any():
        examples = df.loc[bad, ["source_row", name]].head(5).to_dict("records")
        raise AnalysisError(f"Outcome {name!r} contains non-numeric, non-missing values; examples: {examples}")
    return converted.astype(float)


def iqr_outliers(values: np.ndarray):
    if len(values) < 4:
        return {"count": 0, "lower_fence": None, "upper_fence": None, "note": "IQR flags not computed for n < 4"}
    q1, q3 = np.percentile(values, [25, 75])
    iqr = q3 - q1
    lo, hi = q1 - 1.5 * iqr, q3 + 1.5 * iqr
    return {"count": int(np.sum((values < lo) | (values > hi))), "lower_fence": float(lo), "upper_fence": float(hi),
            "note": "Screening flag only; observations remain in the analysis"}


def describe(values: np.ndarray, unit: str):
    values = np.asarray(values, dtype=float)
    ans = {"n": int(len(values)), "unit": unit}
    if not len(values):
        return ans
    ans.update({
        "mean": float(np.mean(values)), "sd": float(np.std(values, ddof=1)) if len(values) > 1 else None,
        "median": float(np.median(values)), "q1": float(np.percentile(values, 25)),
        "q3": float(np.percentile(values, 75)), "min": float(np.min(values)), "max": float(np.max(values)),
        "iqr_outliers": iqr_outliers(values),
    })
    return ans


def normal_cdf_interval(estimate, se, alpha):
    if not np.isfinite(estimate) or not np.isfinite(se):
        return None
    z = stats.norm.ppf(1 - alpha / 2)
    return [float(estimate - z * se), float(estimate + z * se)]


def bootstrap_effect(groups, effect_func, paired, seed, reps, alpha):
    if reps <= 0:
        return None, "not requested"
    rng = np.random.default_rng(seed)
    estimates = []
    try:
        if paired:
            a = np.asarray(groups[0], float)
            b = np.asarray(groups[1], float) if len(groups) > 1 else None
            for _ in range(reps):
                idx = rng.integers(0, len(a), len(a))
                val = effect_func(a[idx], b[idx])
                if np.isfinite(val):
                    estimates.append(float(val))
        else:
            arrays = [np.asarray(g, float) for g in groups]
            for _ in range(reps):
                resampled = [g[rng.integers(0, len(g), len(g))] for g in arrays]
                val = effect_func(*resampled)
                if np.isfinite(val):
                    estimates.append(float(val))
    except (ValueError, FloatingPointError, ZeroDivisionError):
        pass
    if len(estimates) < max(20, reps // 2):
        return None, f"not estimable: only {len(estimates)} finite bootstrap replicates"
    lo, hi = np.percentile(estimates, [100 * alpha / 2, 100 * (1 - alpha / 2)])
    return [float(lo), float(hi)], f"percentile bootstrap, {reps} resamples, seed={seed}, {len(estimates)} finite"


def hedges_g(a, b):
    na, nb = len(a), len(b)
    if na < 2 or nb < 2:
        return float("nan")
    sp2 = ((na - 1) * np.var(a, ddof=1) + (nb - 1) * np.var(b, ddof=1)) / (na + nb - 2)
    if sp2 == 0:
        return 0.0 if np.mean(a) == np.mean(b) else float("nan")
    d = (np.mean(a) - np.mean(b)) / math.sqrt(sp2)
    return float((1 - 3 / (4 * (na + nb) - 9)) * d)


def eta_squared(groups):
    all_values = np.concatenate(groups)
    total = np.sum((all_values - np.mean(all_values)) ** 2)
    if total == 0:
        return 0.0
    return float(sum(len(g) * (np.mean(g) - np.mean(all_values)) ** 2 for g in groups) / total)


def epsilon_squared(groups):
    all_values = np.concatenate(groups)
    if np.all(all_values == all_values[0]):
        return 0.0
    h = stats.kruskal(*groups).statistic
    return float(max(0.0, (h - len(groups) + 1) / (len(all_values) - len(groups))))


def kendall_w(matrix):
    # matrix is blocks x conditions, differences are represented by repeated rows.
    stat = stats.friedmanchisquare(*[matrix[:, j] for j in range(matrix.shape[1])])
    return float(stat.statistic / (matrix.shape[0] * (matrix.shape[1] - 1)))


def rank_biserial_independent(a, b):
    u = stats.mannwhitneyu(a, b, alternative="two-sided", method="auto").statistic
    return float(2 * u / (len(a) * len(b)) - 1)


def rank_biserial_paired(differences):
    d = np.asarray(differences, float)
    d = d[d != 0]
    if not len(d):
        return 0.0
    ranks = stats.rankdata(np.abs(d))
    wp, wm = np.sum(ranks[d > 0]), np.sum(ranks[d < 0])
    return float((wp - wm) / (wp + wm))


def adjust_family(results, method, planned_ids, failed_ids):
    """Adjust without redefining a planned family as only its successful members.

    Bonferroni can conservatively use the prespecified planned m when members fail.
    Holm and BH need the complete ordered/ranked p-value set, so mixed families have
    undefined adjusted p-values and return an explicit multiplicity error instead.
    """
    valid = [r for r in results if r.get("p_value") is not None and np.isfinite(r["p_value"])]
    planned_size = len(planned_ids)
    if not valid:
        return {"method": method, "adjusted_p_status": "unavailable_no_successful_p_values", "error": None}
    raw = np.array([r["p_value"] for r in valid], float)
    mixed = bool(failed_ids)
    error = None
    status = "adjusted_using_planned_family"
    if method == "none":
        adjusted = raw.copy()
    elif method == "bonferroni":
        adjusted = np.minimum(raw * planned_size, 1)
        if mixed:
            status = "adjusted_conservatively_using_planned_family_size_with_failed_members"
    elif method in {"holm", "bh"} and mixed:
        adjusted = np.full(len(valid), np.nan)
        status = "suppressed_undefined_with_failed_planned_members"
        error = {"method": method, "code": "multiplicity_undefined_for_incomplete_planned_family",
                 "planned_ids": planned_ids, "failed_ids": failed_ids,
                 "error": f"{method} adjusted p-values are undefined when planned family members have no p-value; adjusted values suppressed rather than shrinking m={planned_size} to {len(valid)}"}
    elif method == "holm":
        adjusted = np.empty(len(valid))
        order = np.argsort(raw)
        running = 0.0
        for rank, idx in enumerate(order):
            running = max(running, min(1.0, (planned_size - rank) * raw[idx]))
            adjusted[idx] = running
    elif method == "bh":
        adjusted = np.empty(len(valid))
        order = np.argsort(raw)[::-1]
        running = 1.0
        for reverse_rank, idx in enumerate(order):
            rank = planned_size - reverse_rank
            running = min(running, raw[idx] * planned_size / rank)
            adjusted[idx] = min(1.0, running)
    else:
        raise AnalysisError(f"Unsupported correction {method}")
    for r, p in zip(valid, adjusted):
        r["p_adjusted"] = float(p) if np.isfinite(p) else None
        r["multiplicity"] = {"method": method, "family_size": planned_size,
                             "planned_family_size": planned_size,
                             "successful_count": len(valid), "failed_count": len(failed_ids),
                             "failed_ids": failed_ids, "adjusted_p_status": status,
                             "scope": "all analyses planned with this family id before execution"}
    return {"method": method, "adjusted_p_status": status, "error": error}


def run_analysis(df, spec, analysis, defaults):
    aid = analysis["id"]
    required = ["estimand", "outcome", "group", "design", "method"]
    missing_keys = [k for k in required if not analysis.get(k)]
    if missing_keys:
        raise AnalysisError(f"Analysis {aid}: missing {missing_keys}")
    outcome, group_col = analysis["outcome"], analysis["group"]
    design, method = analysis["design"], analysis["method"]
    if method not in METHODS:
        raise AnalysisError(f"Analysis {aid}: unsupported method {method!r}")
    expected_design = ("paired" if method in {"paired_t", "wilcoxon"} else
                       "repeated" if method == "friedman" else "independent")
    if design != expected_design:
        raise AnalysisError(f"Analysis {aid}: method {method} requires design={expected_design}, not {design}")
    for field in [outcome, group_col]:
        if field not in df:
            raise AnalysisError(f"Analysis {aid}: required field is absent: {field}")
    unit_label = analysis.get("unit_label", "not supplied")
    alpha = float(analysis.get("alpha", defaults.get("alpha", 0.05)))
    if not 0 < alpha < 1:
        raise AnalysisError(f"Analysis {aid}: alpha must be between 0 and 1")
    alternative = analysis.get("alternative", "two-sided")
    if alternative not in {"two-sided", "less", "greater"}:
        raise AnalysisError(f"Analysis {aid}: invalid alternative")
    if method in {"anova", "welch_anova", "kruskal", "friedman"} and alternative != "two-sided":
        raise AnalysisError(f"Analysis {aid}: omnibus methods support only two-sided")

    work = df.copy()
    missing_tokens = defaults["missing_tokens"]
    work["_outcome"] = numeric_column(work, outcome, missing_tokens)
    exclusion_reasons = []
    missing_outcome = work["_outcome"].isna()
    missing_group = declared_missing(work[group_col], missing_tokens)
    pair_col = analysis.get("pair") or analysis.get("unit")
    if design in {"paired", "repeated"} and not pair_col:
        raise AnalysisError(f"Analysis {aid}: paired/repeated designs require pair (independent block/subject id)")
    missing_pair = declared_missing(work[pair_col], missing_tokens) if pair_col else pd.Series(False, index=work.index)
    keep = ~(missing_outcome | missing_group | missing_pair)
    excluded = work.loc[~keep].copy()
    for idx, row in excluded.iterrows():
        reasons = []
        if missing_outcome.loc[idx]: reasons.append("missing outcome")
        if missing_group.loc[idx]: reasons.append("missing group")
        if pair_col and missing_pair.loc[idx]: reasons.append("missing pair/block")
        raw_record = {str(k): clean(v) for k, v in row.drop(labels=["_outcome"]).items()}
        exclusion_reasons.append({"source_row": int(row.source_row), "analysis_id": aid,
                                  "outcome_raw": clean(row[outcome]), "group_raw": clean(row[group_col]),
                                  "pair_raw": clean(row[pair_col]) if pair_col else None,
                                  "reasons": "; ".join(reasons),
                                  "raw_record_json": json.dumps(raw_record, ensure_ascii=False, sort_keys=True)})
    work = work.loc[keep].copy()
    if work.empty:
        raise AnalysisError(f"Analysis {aid}: no complete outcome/group/pair rows")

    observed = list(pd.unique(work[group_col]))
    requested_order = analysis.get("group_order")
    if requested_order:
        if not isinstance(requested_order, list) or len(set(requested_order)) != len(requested_order):
            raise AnalysisError(f"Analysis {aid}: group_order must contain unique labels")
        absent = [g for g in requested_order if g not in observed]
        extra = [g for g in observed if g not in requested_order]
        if absent or extra:
            raise AnalysisError(f"Analysis {aid}: group_order mismatch; absent={absent}, unlisted={extra}")
        order = requested_order
    else:
        order = sorted(observed, key=lambda x: str(x))
    if len(order) < 2:
        raise AnalysisError(f"Analysis {aid}: requires at least two observed groups; found {order}")
    if method in {"paired_t", "wilcoxon"} and len(order) != 2:
        raise AnalysisError(f"Analysis {aid}: paired two-group method requires exactly two groups")
    if method in {"anova", "welch_anova", "kruskal", "friedman"} and len(order) < 3:
        raise AnalysisError(f"Analysis {aid}: multi-group method requires at least three groups")

    warnings = []
    if design == "independent" and analysis.get("unit"):
        unit = analysis["unit"]
        if unit not in work:
            raise AnalysisError(f"Analysis {aid}: independent sampling unit field is absent: {unit}")
        duplicated = work[unit].duplicated(keep=False) & work[unit].notna()
        if duplicated.any():
            examples = work.loc[duplicated, unit].astype(str).head(5).tolist()
            raise AnalysisError(f"Analysis {aid}: unit {unit!r} repeats across analysis rows; independent-unit assumption violated: {examples}")
    elif design == "independent":
        warnings.append("No sampling-unit field supplied; rows are assumed independent. Verify this against the design.")

    sample = work.copy()
    sample["analysis_id"] = aid
    sample["analysis_group"] = sample[group_col].astype(str)
    sample["analysis_group_raw"] = sample[group_col]
    sample["analysis_outcome"] = sample["_outcome"]
    sample["analysis_outcome_raw"] = sample[outcome]
    groups = [sample.loc[sample[group_col] == g, "_outcome"].to_numpy(float) for g in order]
    descriptives = {str(g): describe(v, unit_label) for g, v in zip(order, groups)}
    contrast = None
    matrix = None

    if design in {"paired", "repeated"}:
        # One row per block x condition is mandatory. Incomplete blocks are explicitly excluded.
        counts = sample.groupby([pair_col, group_col], dropna=False).size()
        bad_counts = counts[counts != 1]
        if len(bad_counts):
            raise AnalysisError(f"Analysis {aid}: duplicate block/group rows (expected one per combination): {bad_counts.head(5).to_dict()}")
        wide = sample.pivot(index=pair_col, columns=group_col, values="_outcome")
        complete = wide[order].notna().all(axis=1)
        incomplete_blocks = wide.index[~complete].tolist()
        if incomplete_blocks:
            rows = sample[sample[pair_col].isin(incomplete_blocks)]
            for _, row in rows.iterrows():
                raw_record = {str(k): clean(v) for k, v in row.drop(labels=["_outcome"]).items()}
                exclusion_reasons.append({"source_row": int(row.source_row), "analysis_id": aid,
                                          "outcome_raw": clean(row[outcome]), "group_raw": clean(row[group_col]),
                                          "pair_raw": clean(row[pair_col]),
                                          "reasons": "incomplete paired/repeated block",
                                          "raw_record_json": json.dumps(raw_record, ensure_ascii=False, sort_keys=True)})
            warnings.append(f"Excluded {len(incomplete_blocks)} incomplete blocks; see excluded_rows.csv")
        sample = sample[sample[pair_col].isin(wide.index[complete])].copy()
        wide = wide.loc[complete, order]
        if wide.empty:
            raise AnalysisError(f"Analysis {aid}: no complete blocks")
        matrix = wide.to_numpy(float)
        groups = [matrix[:, j] for j in range(len(order))]
        descriptives = {str(g): describe(matrix[:, j], unit_label) for j, g in enumerate(order)}
        contrast = f"{order[1]} - {order[0]}" if len(order) == 2 else None
        differences = matrix[:, 1] - matrix[:, 0] if len(order) == 2 else None
    else:
        contrast = f"{order[0]} - {order[1]}" if len(order) == 2 else None

    result = {
        "id": aid, "estimand": analysis["estimand"], "outcome": outcome, "predictor": group_col,
        "design": design, "sampling_unit": analysis.get("unit") or pair_col or "row (assumed)",
        "pair_block": pair_col if design in {"paired", "repeated"} else None,
        "group_order": [str(g) for g in order], "contrast": contrast, "method": method,
        "alternative": alternative, "alpha": alpha, "unit": unit_label,
        "analysis_n": int(len(sample)), "complete_blocks": int(matrix.shape[0]) if matrix is not None else None,
        "descriptives": descriptives, "warnings": warnings,
        "decision_rule": "Use adjusted p when a multiplicity family is declared; p >= alpha is not evidence of equivalence.",
    }

    # Effects and tests are explicit; no diagnostic-driven test switching occurs.
    if method in {"welch_t", "student_t"}:
        a, b = groups
        if len(a) < 2 or len(b) < 2:
            raise AnalysisError(f"Analysis {aid}: t-test needs n >= 2 in each group")
        equal_var = method == "student_t"
        test = stats.ttest_ind(a, b, equal_var=equal_var, alternative=alternative)
        va, vb = np.var(a, ddof=1), np.var(b, ddof=1)
        if equal_var and va + vb == 0:
            raise AnalysisError(f"Analysis {aid}: zero pooled variance; t statistic and CI are undefined")
        if not equal_var and va + vb == 0:
            raise AnalysisError(f"Analysis {aid}: zero variance in both groups; t statistic and CI are undefined")
        se = math.sqrt(va / len(a) + vb / len(b))
        estimate = float(np.mean(a) - np.mean(b))
        if equal_var:
            dfree = len(a) + len(b) - 2
        else:
            dfree = (va / len(a) + vb / len(b)) ** 2 / ((va / len(a)) ** 2 / (len(a) - 1) + (vb / len(b)) ** 2 / (len(b) - 1))
        tcrit = stats.t.ppf(1 - alpha / 2, dfree)
        ci = [float(estimate - tcrit * se), float(estimate + tcrit * se)] if alternative == "two-sided" else None
        g = hedges_g(a, b)
        gse = math.sqrt((len(a) + len(b)) / (len(a) * len(b)) + g * g / (2 * (len(a) + len(b) - 2))) if np.isfinite(g) else float("nan")
        result.update({"statistic_name": "t", "statistic": float(test.statistic), "df": float(dfree), "p_value": float(test.pvalue),
                       "primary_estimate": {"name": "mean difference", "estimate": estimate, "ci": ci,
                                            "ci_method": "two-sided t CI; one-sided alternatives have no two-sided CI"},
                       "effect_size": {"name": "Hedges g", "estimate": g, "ci": normal_cdf_interval(g, gse, alpha),
                                       "ci_method": "approximate normal CI using large-sample variance"}})
    elif method == "mann_whitney":
        a, b = groups
        test = stats.mannwhitneyu(a, b, alternative=alternative, method="auto")
        effect = rank_biserial_independent(a, b)
        seed = int(defaults.get("seed", 20261213)) + int(hashlib.sha256(aid.encode()).hexdigest()[:8], 16) % 100000
        ci, ci_method = bootstrap_effect([a, b], rank_biserial_independent, False, seed,
                                         int(defaults.get("bootstrap", 2000)), alpha)
        result.update({"statistic_name": "Mann-Whitney U (first group)", "statistic": float(test.statistic), "p_value": float(test.pvalue),
                       "p_method": "scipy auto (exact/asymptotic according to ties and size)",
                       "primary_estimate": {"name": "rank-biserial correlation", "estimate": effect, "ci": ci, "ci_method": ci_method},
                       "effect_size": {"name": "rank-biserial correlation", "estimate": effect, "ci": ci, "ci_method": ci_method}})
    elif method == "paired_t":
        d = differences
        if len(d) < 2:
            raise AnalysisError(f"Analysis {aid}: paired t-test needs at least two complete pairs")
        sd = np.std(d, ddof=1)
        if sd == 0:
            raise AnalysisError(f"Analysis {aid}: zero variance of paired differences; t statistic and CI are undefined")
        test = stats.ttest_rel(groups[1], groups[0], alternative=alternative)
        mean_d = float(np.mean(d))
        se = sd / math.sqrt(len(d))
        tcrit = stats.t.ppf(1 - alpha / 2, len(d) - 1)
        ci = [float(mean_d - tcrit * se), float(mean_d + tcrit * se)] if alternative == "two-sided" else None
        dz = mean_d / sd
        dz_se = math.sqrt(1 / len(d) + dz * dz / (2 * len(d)))
        result.update({"statistic_name": "t", "statistic": float(test.statistic), "df": len(d) - 1, "p_value": float(test.pvalue),
                       "primary_estimate": {"name": "mean paired difference", "estimate": mean_d, "ci": ci,
                                            "ci_method": "two-sided paired t CI"},
                       "effect_size": {"name": "Cohen dz", "estimate": float(dz), "ci": normal_cdf_interval(dz, dz_se, alpha),
                                       "ci_method": "approximate normal CI"}})
    elif method == "wilcoxon":
        d = differences
        nonzero = d[d != 0]
        effect = rank_biserial_paired(d)
        if not len(nonzero):
            statistic, p = 0.0, 1.0
            warnings.append("All paired differences are zero; signed-rank statistic is degenerate and p is reported as 1.")
        else:
            test = stats.wilcoxon(d, zero_method="wilcox", alternative=alternative, method="auto")
            statistic, p = float(test.statistic), float(test.pvalue)
        seed = int(defaults.get("seed", 20261213)) + int(hashlib.sha256(aid.encode()).hexdigest()[:8], 16) % 100000
        ci, ci_method = bootstrap_effect([np.zeros(len(d)), d], lambda _z, dd: rank_biserial_paired(dd), True, seed,
                                         int(defaults.get("bootstrap", 2000)), alpha)
        result.update({"statistic_name": "Wilcoxon signed-rank W", "statistic": statistic, "p_value": p,
                       "p_method": "scipy auto; zero differences omitted by zero_method=wilcox",
                       "primary_estimate": {"name": "matched rank-biserial correlation", "estimate": effect, "ci": ci, "ci_method": ci_method},
                       "effect_size": {"name": "matched rank-biserial correlation", "estimate": effect, "ci": ci, "ci_method": ci_method}})
    elif method in {"anova", "welch_anova"}:
        if any(len(g) < 2 for g in groups):
            raise AnalysisError(f"Analysis {aid}: ANOVA needs n >= 2 in every group")
        if method == "anova":
            test = stats.f_oneway(*groups)
            statistic, p, df1, df2 = float(test.statistic), float(test.pvalue), len(groups) - 1, int(sum(map(len, groups)) - len(groups))
            if np.sum(np.var(np.concatenate(groups))) == 0:
                raise AnalysisError(f"Analysis {aid}: all outcomes are constant; ANOVA is undefined")
            method_note = "ordinary one-way ANOVA; equal population variances assumed"
        else:
            if any(np.var(g, ddof=1) == 0 for g in groups):
                raise AnalysisError(f"Analysis {aid}: Welch ANOVA requires positive within-group variance in every group")
            ns = np.array([len(g) for g in groups], float)
            variances = np.array([np.var(g, ddof=1) for g in groups])
            means = np.array([np.mean(g) for g in groups])
            weights = ns / variances
            sw = weights.sum()
            weighted_mean = np.sum(weights * means) / sw
            k = len(groups)
            term = np.sum((1 - weights / sw) ** 2 / (ns - 1))
            statistic = float((np.sum(weights * (means - weighted_mean) ** 2) / (k - 1)) /
                              (1 + 2 * (k - 2) / (k ** 2 - 1) * term))
            df1 = k - 1
            df2 = float((k ** 2 - 1) / (3 * term))
            p = float(stats.f.sf(statistic, df1, df2))
            method_note = "Welch one-way ANOVA; unequal variances accommodated"
        effect = eta_squared(groups)
        seed = int(defaults.get("seed", 20261213)) + int(hashlib.sha256(aid.encode()).hexdigest()[:8], 16) % 100000
        ci, ci_method = bootstrap_effect(groups, lambda *g: eta_squared(list(g)), False, seed, int(defaults.get("bootstrap", 2000)), alpha)
        result.update({"statistic_name": "F", "statistic": statistic, "df": [df1, df2], "p_value": p, "p_method": method_note,
                       "primary_estimate": {"name": "eta squared", "estimate": effect, "ci": ci, "ci_method": ci_method},
                       "effect_size": {"name": "eta squared", "estimate": effect, "ci": ci, "ci_method": ci_method}})
    elif method == "kruskal":
        all_values = np.concatenate(groups)
        if np.all(all_values == all_values[0]):
            statistic, p = 0.0, 1.0
            warnings.append("All outcomes identical; Kruskal-Wallis H is degenerate and p is reported as 1.")
        else:
            test = stats.kruskal(*groups)
            statistic, p = float(test.statistic), float(test.pvalue)
        effect = epsilon_squared(groups)
        seed = int(defaults.get("seed", 20261213)) + int(hashlib.sha256(aid.encode()).hexdigest()[:8], 16) % 100000
        ci, ci_method = bootstrap_effect(groups, lambda *g: epsilon_squared(list(g)), False, seed, int(defaults.get("bootstrap", 2000)), alpha)
        result.update({"statistic_name": "Kruskal-Wallis H", "statistic": statistic, "df": len(groups) - 1, "p_value": p,
                       "p_method": "chi-square approximation with tie correction via scipy",
                       "primary_estimate": {"name": "epsilon squared", "estimate": effect, "ci": ci, "ci_method": ci_method},
                       "effect_size": {"name": "epsilon squared", "estimate": effect, "ci": ci, "ci_method": ci_method}})
    elif method == "friedman":
        if matrix.shape[0] < 2:
            raise AnalysisError(f"Analysis {aid}: Friedman needs at least two complete blocks")
        try:
            test = stats.friedmanchisquare(*[matrix[:, j] for j in range(matrix.shape[1])])
        except ValueError as e:
            raise AnalysisError(f"Analysis {aid}: Friedman failed (constant/degenerate blocks): {e}") from e
        if not np.isfinite(test.statistic):
            raise AnalysisError(f"Analysis {aid}: Friedman statistic is undefined (constant/degenerate blocks)")
        effect = kendall_w(matrix)
        # Resample whole blocks, preserving repeated-measures dependence.
        seed = int(defaults.get("seed", 20261213)) + int(hashlib.sha256(aid.encode()).hexdigest()[:8], 16) % 100000
        reps = int(defaults.get("bootstrap", 2000))
        rng = np.random.default_rng(seed)
        estimates = []
        for _ in range(reps):
            idx = rng.integers(0, matrix.shape[0], matrix.shape[0])
            try:
                w = kendall_w(matrix[idx])
                if np.isfinite(w): estimates.append(w)
            except ValueError:
                pass
        if len(estimates) >= max(20, reps // 2):
            ci = [float(x) for x in np.percentile(estimates, [100 * alpha / 2, 100 * (1 - alpha / 2)])]
            ci_method = f"block percentile bootstrap, {reps} resamples, seed={seed}"
        else:
            ci, ci_method = None, "not estimable from finite block bootstrap replicates"
        result.update({"statistic_name": "Friedman chi-square", "statistic": float(test.statistic), "df": len(groups) - 1,
                       "p_value": float(test.pvalue), "p_method": "chi-square approximation; complete blocks only",
                       "primary_estimate": {"name": "Kendall W", "estimate": effect, "ci": ci, "ci_method": ci_method},
                       "effect_size": {"name": "Kendall W", "estimate": effect, "ci": ci, "ci_method": ci_method}})

    if result.get("p_value") is not None and not np.isfinite(result["p_value"]):
        raise AnalysisError(f"Analysis {aid}: test produced a non-finite p-value")
    result["warnings"] = warnings
    return result, sample, exclusion_reasons


def make_report(payload):
    lines = ["# Statistical inference report", "", f"Status: **{payload['status']}**", "",
             "Methods were selected in the specification before testing; no Shapiro/Levene-driven automatic switching was used.", ""]
    lineage = payload["lineage"]
    lines += ["## Source lineage", "", f"- Source SHA-256: `{lineage['input_sha256']}`",
              f"- Source rows returned: {lineage['returned_rows']}", f"- SQL query: `{lineage.get('query') or 'not applicable (CSV)'}`", ""]
    for r in payload["results"]:
        lines += [f"## {r['id']}", "", f"- Estimand: {r['estimand']}", f"- Outcome / predictor: `{r['outcome']}` / `{r['predictor']}`",
                  f"- Design / sampling unit: {r['design']} / `{r['sampling_unit']}`", f"- Method: {r['method']}; analysis n = {r['analysis_n']}"]
        if r.get("complete_blocks") is not None: lines.append(f"- Complete blocks: {r['complete_blocks']}")
        if r.get("contrast"): lines.append(f"- Contrast direction: {r['contrast']}")
        lines += ["", "| Group | n | Mean | SD | Median | Q1 | Q3 | Min | Max | IQR flags | Unit |", "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|"]
        for g, d in r["descriptives"].items():
            lines.append(f"| {g} | {d['n']} | {fmt(d.get('mean'))} | {fmt(d.get('sd'))} | {fmt(d.get('median'))} | {fmt(d.get('q1'))} | {fmt(d.get('q3'))} | {fmt(d.get('min'))} | {fmt(d.get('max'))} | {d.get('iqr_outliers', {}).get('count', '')} | {d['unit']} |")
        pe = r["primary_estimate"]
        lines += ["", f"- {r['statistic_name']} = {fmt(r['statistic'])}; df = {fmt(r.get('df'))}; raw p = {fmt(r.get('p_value'))}; adjusted p = {fmt(r.get('p_adjusted'))}",
                  f"- {pe['name']} = {fmt(pe['estimate'])}; {100*(1-r['alpha']):g}% CI = {fmt(pe.get('ci'))} ({pe.get('ci_method')})",
                  f"- Multiplicity: {r.get('multiplicity', {'method':'none','family_size':1})}"]
        for w in r["warnings"]: lines.append(f"- Warning: {w}")
        lines += ["", "Interpretation requires the estimand, design, effect magnitude, interval, assumptions and scientific context. A non-significant result is not equivalence; equivalence requires a prespecified margin and an appropriate equivalence procedure.", ""]
    if payload.get("multiplicity_families"):
        lines += ["## Planned multiplicity families", ""]
        for family in payload["multiplicity_families"]:
            lines.append(f"- {family['family_id']}: planned={family['planned_ids']}; successful={family['successful_ids']}; failed={family['failed_ids']}; planned size={family['planned_size']}; adjusted-p status={family['adjusted_p_status']}.")
        lines.append("")
    if payload["errors"]:
        lines += ["## Analysis errors", ""] + [f"- {e['analysis_id']}: {e['error']}" for e in payload["errors"]]
    if payload.get("multiplicity_errors"):
        lines += ["## Multiplicity errors", ""] + [f"- {e['family_id']}: {e['error']}" for e in payload["multiplicity_errors"]]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--input", required=True, type=Path, help="CSV or SQLite database (read-only)")
    parser.add_argument("--spec", required=True, type=Path, help="UTF-8 analysis JSON specification")
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--case-id", default=None, help="optional exact task case identifier preserved in success/failure results")
    parser.add_argument("--overwrite", action="store_true", help="Replace only this program's generated artifacts")
    args = parser.parse_args(argv)
    out = args.output_dir.resolve()
    source = args.input.resolve()
    spec_path = args.spec.resolve()
    if out == source or out == spec_path:
        parser.error("output-dir must be a directory distinct from inputs")
    out.mkdir(parents=True, exist_ok=True)
    collisions = [p for p in [source, spec_path] if p.parent == out and p.name in GENERATED]
    if collisions:
        raise AnalysisError(f"Refusing to overwrite input/spec: {collisions}")
    if list(out.iterdir()) and not args.overwrite:
        raise AnalysisError("Output directory is not empty; choose a new directory or use --overwrite for generated artifacts")
    try:
        spec = load_spec(spec_path)
        spec_hash = sha256(spec_path)
        df, lineage = load_data(source, spec)
        lineage["spec_path"] = str(spec_path)
        lineage["spec_sha256"] = spec_hash
        defaults = {"alpha": spec.get("alpha", 0.05), "bootstrap": spec.get("bootstrap", 2000),
                    "seed": spec.get("seed", 20261213), "missing_tokens": spec["missing_tokens"]}
        if not isinstance(defaults["bootstrap"], int) or defaults["bootstrap"] < 0:
            raise AnalysisError("bootstrap must be a nonnegative integer")
        raw = df.drop(columns="source_row")
        missing_masks = {c: declared_missing(raw[c], spec["missing_tokens"]) for c in raw.columns}
        audit = {
            "rows": len(df), "missing_by_field": {c: int(missing_masks[c].sum()) for c in raw.columns},
            "declared_missing_tokens": spec["missing_tokens"],
            "raw_missing_token_counts": {c: {token: int((raw[c].astype("string").str.strip() == token).sum())
                                               for token in spec["missing_tokens"]} for c in raw.columns},
            "full_row_duplicates": int(raw.duplicated().sum()),
            "full_duplicate_source_rows": df.loc[raw.duplicated(keep=False), "source_row"].astype(int).tolist(),
            "policy": "Only declared literal missing tokens are excluded per analysis and listed with raw values. IQR outliers and duplicates are flagged, never silently removed.",
        }
        correction = spec.get("correction", "none")
        # Freeze every planned family before any analysis executes. Later failures
        # cannot silently remove a member or reduce its planned family size.
        families = {}
        for analysis in spec["analyses"]:
            family_id = analysis.get("family", "default")
            family = families.setdefault(family_id, {"family_id": family_id, "method": correction,
                                                       "planned_ids": [], "successful_ids": [], "failed_ids": []})
            family["planned_ids"].append(analysis["id"])
        results, samples, exclusions, errors = [], [], [], []
        for analysis in spec["analyses"]:
            family_id = analysis.get("family", "default")
            try:
                r, s, e = run_analysis(df, spec, analysis, defaults)
                results.append(r); samples.append(s); exclusions.extend(e)
                families[family_id]["successful_ids"].append(analysis["id"])
            except (AnalysisError, ValueError, FloatingPointError) as exc:
                errors.append({"analysis_id": analysis.get("id", "unknown"), "error": str(exc)})
                families[family_id]["failed_ids"].append(analysis["id"])
        multiplicity_errors = []
        by_id = {r["id"]: r for r in results}
        for family_id, family in families.items():
            family["planned_size"] = len(family["planned_ids"])
            family_results = [by_id[aid] for aid in family["successful_ids"]]
            adjustment = adjust_family(family_results, correction, family["planned_ids"], family["failed_ids"])
            family["adjusted_p_status"] = adjustment["adjusted_p_status"]
            if adjustment["error"]:
                family["multiplicity_error"] = adjustment["error"]["error"]
                multiplicity_errors.append({"family_id": family_id, **adjustment["error"]})
        status = "error" if errors else "success"
        payload = {
            "case_id": args.case_id, "status": status, "skill": "research-statistical-inference", "script_version": VERSION,
            "lineage": lineage, "results": results, "errors": errors,
            "multiplicity_families": list(families.values()), "multiplicity_errors": multiplicity_errors,
            "artifacts": {"report": "report.md", "analysis_sample": "analysis_sample.csv",
                          "excluded_rows": "excluded_rows.csv", "audit": "audit.json"},
            "software": {"python": platform.python_version(), "numpy": np.__version__, "pandas": pd.__version__, "scipy": scipy.__version__},
            "commands": {"argv": sys.argv if argv is None else [sys.argv[0]] + list(argv), "seed": defaults["seed"], "bootstrap": defaults["bootstrap"]},
            "limitations": ["IQR flags are not proof of error.", "Bootstrap and approximate effect-size CIs are labeled and are not exact small-sample intervals.",
                            "Omnibus significance does not identify which groups differ.", "No causation is established without an appropriate design and identification assumptions."],
        }
        dump(out / "audit.json", audit)
        if samples:
            pd.concat(samples, ignore_index=True).drop(columns=["_outcome"], errors="ignore").to_csv(out / "analysis_sample.csv", index=False)
        else:
            pd.DataFrame(columns=["source_row", "analysis_id"]).to_csv(out / "analysis_sample.csv", index=False)
        pd.DataFrame(exclusions, columns=["source_row", "analysis_id", "outcome_raw", "group_raw", "pair_raw", "reasons", "raw_record_json"]).to_csv(out / "excluded_rows.csv", index=False)
        dump(out / "result.json", payload)
        (out / "report.md").write_text(make_report(payload), encoding="utf-8")
        if errors:
            print(f"ERROR: {len(errors)} analysis/analyses failed; partial diagnostics saved in {out}", file=sys.stderr)
            return 2
        print(json.dumps({"status": status, "analyses": len(results), "output_dir": str(out)}, ensure_ascii=False))
        return 0
    except AnalysisError as exc:
        error = {"case_id": args.case_id, "status": "error", "skill": "research-statistical-inference", "script_version": VERSION,
                 "results": [], "artifacts": {}, "multiplicity_families": [], "multiplicity_errors": [],
                 "errors": [{"analysis_id": "source/spec", "error": str(exc)}]}
        dump(out / "result.json", error)
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        # Unexpected failures remain loud and nonzero; do not emit a success claim.
        print(f"UNEXPECTED ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(3)
