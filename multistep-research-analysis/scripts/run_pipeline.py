#!/usr/bin/env python3
"""Deterministic, checkpointed CSV/SQLite scientific analysis pipeline.

No network access or third-party services are used. pandas, numpy, scipy and
matplotlib are required and checked before execution.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import random
import re
import shutil
import sqlite3
import sys
import tempfile
from typing import Any

PIPELINE_VERSION = "1.1.0"
STEPS = ("import", "align", "clean", "analyze", "tables", "figures", "report")
SAFE_ID = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")


class PipelineError(RuntimeError):
    """A user-facing, reproducible pipeline failure."""


def require_capabilities() -> None:
    missing = []
    for module in ("numpy", "pandas", "scipy", "matplotlib"):
        try:
            __import__(module)
        except ImportError:
            missing.append(module)
    if missing:
        raise PipelineError("Missing required modules: " + ", ".join(missing))


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def atomic_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write_json(path: Path, value: Any) -> None:
    atomic_bytes(path, (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8"))


def read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def safe_identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or not SAFE_ID.fullmatch(value):
        raise PipelineError(f"{label} must match {SAFE_ID.pattern}: {value!r}")
    return value


def relative_output(run_dir: Path, value: Any) -> Path:
    if not isinstance(value, str) or not value or Path(value).is_absolute() or ".." in Path(value).parts:
        raise PipelineError(f"Artifact path must be nonempty relative path without '..': {value!r}")
    path = run_dir / value
    if path.suffix == "":
        raise PipelineError(f"Artifact path needs a file extension: {value!r}")
    return path


def json_value(value: Any) -> Any:
    """Convert numpy/pandas scalars and nonfinite values to strict JSON values."""
    import numpy as np

    if value is None:
        return None
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, np.bool_):
        return bool(value)
    if isinstance(value, dict):
        return {str(key): json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, np.ndarray)):
        return [json_value(item) for item in value]
    return value


def dataframe_schema(frame: Any) -> list[dict[str, str]]:
    return [{"name": str(column), "dtype": str(dtype)} for column, dtype in frame.dtypes.items()]


def schema_change(before: list[dict[str, str]], after: list[dict[str, str]]) -> dict[str, Any]:
    before_map = {item["name"]: item["dtype"] for item in before}
    after_map = {item["name"]: item["dtype"] for item in after}
    return {
        "input": before,
        "output": after,
        "added": sorted(after_map.keys() - before_map.keys()),
        "removed": sorted(before_map.keys() - after_map.keys()),
        "dtype_changed": sorted(
            name for name in before_map.keys() & after_map.keys() if before_map[name] != after_map[name]
        ),
    }


def row_change(before: int | None, after: int | None, note: str = "") -> dict[str, Any]:
    return {
        "input": before,
        "output": after,
        "change": after - before if before is not None and after is not None else None,
        "note": note,
    }


def write_frame(frame: Any, path: Path) -> None:
    data = frame.to_csv(index=False, lineterminator="\n", float_format="%.17g").encode("utf-8")
    atomic_bytes(path, data)


def resolve_input(plan_path: Path, value: str) -> Path:
    path = Path(value)
    return path.resolve() if path.is_absolute() else (plan_path.parent / path).resolve()


def validate_plan(plan: dict[str, Any], plan_path: Path) -> None:
    if plan.get("plan_version") != "1.0":
        raise PipelineError("plan_version must be '1.0'")
    safe_identifier(plan.get("analysis_id"), "analysis_id")
    if not isinstance(plan.get("case_id"), str) or not plan["case_id"]:
        raise PipelineError("case_id must be a nonempty string")
    source = plan.get("input")
    if not isinstance(source, dict):
        raise PipelineError("input object is required")
    safe_identifier(source.get("id"), "input.id")
    if source.get("format") not in ("csv", "sqlite"):
        raise PipelineError("input.format must be csv or sqlite")
    if not isinstance(source.get("path"), str) or not source["path"]:
        raise PipelineError("input.path is required")
    if source["format"] == "sqlite" and not (source.get("query") or source.get("table")):
        raise PipelineError("SQLite input requires query or table")
    alignment = plan.get("alignment", {})
    if not isinstance(alignment.get("columns", {}), dict):
        raise PipelineError("alignment.columns must be an object mapping source to canonical names")
    targets = list(alignment.get("columns", {}).values())
    if len(targets) != len(set(targets)):
        raise PipelineError("alignment canonical column names must be unique")
    if not isinstance(plan.get("data_dictionary", {}), dict):
        raise PipelineError("data_dictionary must be an object keyed by canonical field")
    if not isinstance(plan.get("cleaning", []), list):
        raise PipelineError("cleaning must be a list of explicit rules")
    analyses = plan.get("analyses")
    if not isinstance(analyses, list) or not analyses:
        raise PipelineError("At least one analysis specification is required")
    seen = set()
    for spec in analyses:
        safe_identifier(spec.get("id"), "analysis.id")
        if spec["id"] in seen:
            raise PipelineError(f"Duplicate analysis id: {spec['id']}")
        seen.add(spec["id"])
        if spec.get("type") not in ("describe", "group_summary", "correlation", "histogram", "linear_regression", "frequency"):
            raise PipelineError(f"Unsupported analysis type: {spec.get('type')!r}")
        if "mean_ci" in spec and not isinstance(spec["mean_ci"], bool):
            raise PipelineError(f"Analysis {spec['id']}: mean_ci must be Boolean and is opt-in")
        if "welch" in spec and not isinstance(spec["welch"], bool):
            raise PipelineError(f"Analysis {spec['id']}: welch must be Boolean and is opt-in")
        if spec.get("welch", False):
            if spec["type"] != "group_summary":
                raise PipelineError(f"Analysis {spec['id']}: welch applies only to group_summary")
            if not isinstance(spec.get("estimand"), str) or not spec["estimand"].strip():
                raise PipelineError(f"Analysis {spec['id']}: explicit Welch inference requires a nonempty estimand")
    analysis_by_id = {spec["id"]: spec for spec in analyses}
    for section, kinds in (("tables", {"describe", "group_summary", "welch_tests", "correlation", "regression_coefficients", "frequency"}),
                           ("figures", {"group_means", "correlation_heatmap", "histogram"})):
        specs = plan.get(section, [])
        if not isinstance(specs, list):
            raise PipelineError(f"{section} must be a list")
        local_seen = set()
        for spec in specs:
            safe_identifier(spec.get("id"), f"{section}.id")
            if spec["id"] in local_seen:
                raise PipelineError(f"Duplicate {section} id: {spec['id']}")
            local_seen.add(spec["id"])
            if spec.get("kind") not in kinds:
                raise PipelineError(f"Unsupported {section} kind: {spec.get('kind')!r}")
            if spec.get("analysis") not in seen:
                raise PipelineError(f"{section} {spec['id']} references unknown analysis {spec.get('analysis')!r}")
            if section == "tables" and spec.get("kind") == "welch_tests" and not analysis_by_id[spec["analysis"]].get("welch", False):
                raise PipelineError(f"Table {spec['id']}: welch_tests requires explicit opt-in Welch analysis with an estimand")
            relative_output(Path("/unused"), spec.get("output"))
    report = plan.get("report", {})
    if not isinstance(report.get("template"), str) or not report["template"]:
        raise PipelineError("report.template is required")
    template = resolve_input(plan_path, report["template"])
    if not template.is_file():
        raise PipelineError(f"Report template not found: {template}")


def import_data(plan: dict[str, Any], plan_path: Path, run_dir: Path) -> tuple[list[Path], dict[str, Any], dict[str, Any], dict[str, Any]]:
    import pandas as pd

    source = plan["input"]
    source_path = resolve_input(plan_path, source["path"])
    raw_path = run_dir / "raw" / (source["id"] + (".sqlite" if source["format"] == "sqlite" else ".csv"))
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    if raw_path.is_file():
        # A failed import may already have preserved raw bytes. Resume from them;
        # if the original remains available, ensure it has not changed.
        source_hash = sha256_file(raw_path)
        if source_path.is_file() and sha256_file(source_path) != source_hash:
            raise PipelineError("Original input hash differs from preserved raw copy; start a new run")
        original_available = source_path.is_file()
    else:
        if not source_path.is_file():
            raise PipelineError(f"Input not found and no preserved raw copy exists: {source_path}")
        temporary = raw_path.with_name(raw_path.name + ".tmp")
        shutil.copyfile(source_path, temporary)
        source_hash = sha256_file(source_path)
        if sha256_file(temporary) != source_hash:
            raise PipelineError("Raw copy hash does not match original input")
        os.replace(temporary, raw_path)
        original_available = True
    provenance: dict[str, Any] = {
        "input_id": source["id"],
        "original_path": str(source_path),
        "original_available_at_import": original_available,
        "original_sha256": source_hash,
        "raw_copy": str(raw_path.relative_to(run_dir)),
        "format": source["format"],
    }
    if source["format"] == "csv":
        options = {"encoding": source.get("encoding", "utf-8"), "delimiter": source.get("delimiter", ",")}
        frame = pd.read_csv(raw_path, dtype=str, keep_default_na=False, encoding=options["encoding"], sep=options["delimiter"])
        provenance["read_options"] = options
        provenance["query"] = None
    else:
        query = source.get("query")
        if query:
            if not re.match(r"^\s*(SELECT|WITH)\b", query, re.IGNORECASE) or ";" in query.rstrip().rstrip(";"):
                raise PipelineError("SQLite query must be one read-only SELECT/WITH statement")
        else:
            table = source["table"].replace('"', '""')
            query = f'SELECT * FROM "{table}"'
        provenance["query"] = query
        provenance["query_sha256"] = sha256_bytes(query.encode("utf-8"))
        provenance["sqlite_version"] = sqlite3.sqlite_version
        uri = raw_path.resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True)
        try:
            frame = pd.read_sql_query(query, connection)
        finally:
            connection.close()
    if len(frame.columns) == 0:
        raise PipelineError("Imported data has no columns")
    if len(set(frame.columns)) != len(frame.columns):
        raise PipelineError("Imported data has duplicate column names")
    imported = run_dir / "data" / "imported.csv"
    provenance_path = run_dir / "provenance" / "import_query.json"
    provenance["rows"] = int(len(frame))
    provenance["columns"] = [str(column) for column in frame.columns]
    write_frame(frame, imported)
    write_json(provenance_path, provenance)
    empty_schema = schema_change([], dataframe_schema(frame))
    return [raw_path, imported, provenance_path], row_change(None, len(frame), "Rows imported from preserved raw input"), empty_schema, {"source": source, "resolved_query": provenance["query"]}


def align_data(plan: dict[str, Any], run_dir: Path) -> tuple[list[Path], dict[str, Any], dict[str, Any], dict[str, Any]]:
    import pandas as pd

    source = run_dir / "data" / "imported.csv"
    frame = pd.read_csv(source, dtype=str, keep_default_na=False)
    before = dataframe_schema(frame)
    mapping = plan.get("alignment", {}).get("columns", {})
    missing_sources = sorted(set(mapping) - set(frame.columns))
    if missing_sources:
        raise PipelineError(f"Alignment source columns absent: {missing_sources}")
    required = plan.get("alignment", {}).get("required", [])
    frame = frame.rename(columns=mapping)
    if len(set(frame.columns)) != len(frame.columns):
        raise PipelineError("Alignment produced duplicate canonical columns")
    missing_required = sorted(set(required) - set(frame.columns))
    if missing_required:
        raise PipelineError(f"Required canonical columns absent after alignment: {missing_required}")
    if plan.get("alignment", {}).get("drop_unmapped", False):
        keep = set(required) | set(mapping.values())
        frame = frame[[column for column in frame.columns if column in keep]]
    dictionary = plan.get("data_dictionary", {})
    undocumented = sorted(column for column in frame.columns if column not in dictionary)
    output = run_dir / "data" / "aligned.csv"
    write_frame(frame, output)
    rules = {"column_mapping": mapping, "required": required, "drop_unmapped": bool(plan.get("alignment", {}).get("drop_unmapped", False)), "undocumented_fields": undocumented}
    return [output], row_change(len(frame), len(frame)), schema_change(before, dataframe_schema(frame)), rules


def clean_data(plan: dict[str, Any], run_dir: Path) -> tuple[list[Path], dict[str, Any], dict[str, Any], dict[str, Any]]:
    import numpy as np
    import pandas as pd

    source = run_dir / "data" / "aligned.csv"
    frame = pd.read_csv(source, dtype=str, keep_default_na=False)
    before_schema = dataframe_schema(frame)
    before_rows = len(frame)
    provenance = []
    for index, rule in enumerate(plan.get("cleaning", []), start=1):
        rule_id = safe_identifier(rule.get("id"), f"cleaning rule {index} id")
        action = rule.get("action")
        record: dict[str, Any] = {"rule_id": rule_id, "action": action, "rows_before": int(len(frame))}
        columns = rule.get("columns", [])
        if isinstance(columns, str):
            columns = [columns]
        missing = sorted(set(columns) - set(frame.columns))
        if missing:
            raise PipelineError(f"Cleaning rule {rule_id}: absent columns {missing}")
        if action == "trim":
            if not columns:
                raise PipelineError(f"Cleaning rule {rule_id}: trim needs columns")
            changed = 0
            for column in columns:
                original = frame[column].copy()
                frame[column] = frame[column].map(lambda value: value.strip() if isinstance(value, str) else value)
                changed += int((original != frame[column]).sum())
            record["values_changed"] = changed
        elif action == "to_numeric":
            if not columns:
                raise PipelineError(f"Cleaning rule {rule_id}: to_numeric needs columns")
            record["columns"] = {}
            for column in columns:
                original = frame[column].copy()
                nonblank = original.notna() & original.astype(str).str.strip().ne("")
                converted = pd.to_numeric(original.replace("", np.nan), errors="coerce")
                invalid = nonblank & converted.isna()
                if invalid.any() and rule.get("on_invalid", "error") == "error":
                    examples = sorted(set(original[invalid].astype(str)))[:5]
                    raise PipelineError(f"Cleaning rule {rule_id}: invalid numeric values in {column}: {examples}")
                frame[column] = converted
                record["columns"][column] = {"blank_or_missing": int((~nonblank).sum()), "invalid_coerced": int(invalid.sum())}
        elif action == "drop_missing":
            if not columns:
                raise PipelineError(f"Cleaning rule {rule_id}: drop_missing needs columns")
            mask = frame[columns].apply(lambda column: column.isna() | column.astype(str).str.strip().eq("")).any(axis=1)
            record["rows_dropped"] = int(mask.sum())
            frame = frame.loc[~mask].copy()
        elif action == "drop_duplicates":
            subset = columns or None
            mask = frame.duplicated(subset=subset, keep="first")
            record["rows_dropped"] = int(mask.sum())
            frame = frame.loc[~mask].copy()
        elif action == "range_filter":
            column = rule.get("column")
            if column not in frame.columns:
                raise PipelineError(f"Cleaning rule {rule_id}: absent range column {column!r}")
            numeric = pd.to_numeric(frame[column], errors="coerce")
            nonblank = frame[column].notna() & frame[column].astype(str).str.strip().ne("")
            invalid = nonblank & numeric.isna()
            if invalid.any():
                examples = sorted(set(frame.loc[invalid, column].astype(str)))[:5]
                raise PipelineError(f"Cleaning rule {rule_id}: nonnumeric range values in {column}: {examples}")
            keep = pd.Series(True, index=frame.index)
            if "min" in rule:
                keep &= numeric >= float(rule["min"])
            if "max" in rule:
                keep &= numeric <= float(rule["max"])
            if "min" not in rule and "max" not in rule:
                raise PipelineError(f"Cleaning rule {rule_id}: range_filter needs min and/or max")
            if bool(rule.get("keep_missing", True)):
                keep |= numeric.isna()
            record["rows_dropped"] = int((~keep).sum())
            frame = frame.loc[keep].copy()
        else:
            raise PipelineError(f"Cleaning rule {rule_id}: unsupported action {action!r}")
        record["rows_after"] = int(len(frame))
        record["rule"] = rule
        provenance.append(record)
    frame = frame.reset_index(drop=True)
    output = run_dir / "data" / "cleaned.csv"
    provenance_path = run_dir / "provenance" / "cleaning.json"
    write_frame(frame, output)
    write_json(provenance_path, {"input": "data/aligned.csv", "input_sha256": sha256_file(source), "output_sha256": sha256_file(output), "rules": provenance})
    rules = {"rule_count": len(provenance), "rules": [item["rule_id"] for item in provenance]}
    return [output, provenance_path], row_change(before_rows, len(frame)), schema_change(before_schema, dataframe_schema(frame)), rules


def complete_cases(frame: Any, columns: list[str]) -> tuple[Any, int]:
    clean = frame.dropna(subset=columns)
    return clean, int(len(frame) - len(clean))


def describe_analysis(frame: Any, spec: dict[str, Any]) -> dict[str, Any]:
    import numpy as np
    if spec.get("mean_ci", False):
        from scipy import stats

    columns = spec.get("columns") or list(frame.select_dtypes(include="number").columns)
    missing = sorted(set(columns) - set(frame.columns))
    if missing:
        raise PipelineError(f"Analysis {spec['id']}: absent columns {missing}")
    results = {}
    for column in columns:
        values = pd_to_numeric(frame[column], spec["id"], column).dropna().to_numpy(dtype=float)
        n = len(values)
        item: dict[str, Any] = {"n": n, "excluded_missing": int(len(frame) - n)}
        if n:
            mean = float(np.mean(values))
            sd = float(np.std(values, ddof=1)) if n > 1 else None
            item.update({"mean": mean, "sd": sd, "min": float(np.min(values)), "q1": float(np.quantile(values, 0.25)), "median": float(np.quantile(values, 0.5)), "q3": float(np.quantile(values, 0.75)), "max": float(np.max(values))})
            item["se"] = sd / math.sqrt(n) if sd is not None else None
            if spec.get("mean_ci", False):
                if n > 1 and sd is not None:
                    margin = float(stats.t.ppf(0.975, n - 1)) * item["se"]
                    item["mean_ci95"] = [mean - margin, mean + margin]
                else:
                    item["mean_ci95"] = None
        results[column] = item
    return {"type": "describe", "columns": columns, "results": results}


def pd_to_numeric(series: Any, analysis_id: str, column: str) -> Any:
    import pandas as pd

    converted = pd.to_numeric(series, errors="coerce")
    blank = series.isna() | series.astype(str).str.strip().eq("")
    invalid = series.notna() & ~blank & converted.isna()
    if invalid.any():
        raise PipelineError(f"Analysis {analysis_id}: {column} contains nonnumeric values; clean or encode explicitly")
    return converted


def group_analysis(frame: Any, spec: dict[str, Any]) -> dict[str, Any]:
    import numpy as np
    from scipy import stats

    group_column = spec.get("group_by")
    columns = spec.get("columns") or []
    if group_column not in frame.columns or not columns:
        raise PipelineError(f"Analysis {spec['id']}: group_by and columns are required")
    if set(columns) - set(frame.columns):
        raise PipelineError(f"Analysis {spec['id']}: absent value columns")
    missing_group = frame[group_column].isna() | frame[group_column].astype(str).str.strip().eq("")
    excluded = int(missing_group.sum())
    grouped_frame = frame.loc[~missing_group].copy()
    grouped_frame["__group__"] = grouped_frame[group_column].astype(str)
    order = spec.get("group_order") or sorted(grouped_frame["__group__"].unique().tolist())
    if set(order) != set(grouped_frame["__group__"].unique()):
        raise PipelineError(f"Analysis {spec['id']}: group_order must list every observed group exactly")
    summaries: dict[str, Any] = {}
    tests: dict[str, Any] = {}
    for column in columns:
        numeric = pd_to_numeric(grouped_frame[column], spec["id"], column)
        grouped_frame["__value__"] = numeric
        per_group = {}
        arrays = []
        for group in order:
            values = grouped_frame.loc[grouped_frame["__group__"] == group, "__value__"].dropna().to_numpy(dtype=float)
            arrays.append(values)
            n = len(values)
            mean = float(np.mean(values)) if n else None
            sd = float(np.std(values, ddof=1)) if n > 1 else None
            se = sd / math.sqrt(n) if sd is not None else None
            per_group[group] = {"n": n, "mean": mean, "sd": sd, "se": se, "median": float(np.median(values)) if n else None}
            if spec.get("mean_ci", False):
                ci = None
                if n > 1 and se is not None:
                    margin = float(stats.t.ppf(0.975, n - 1)) * se
                    ci = [mean - margin, mean + margin]
                per_group[group]["mean_ci95"] = ci
        summaries[column] = per_group
        if spec.get("welch", False):
            if len(order) != 2:
                raise PipelineError(f"Analysis {spec['id']}: explicit Welch inference requires exactly two groups")
            a, b = arrays
            test: dict[str, Any] = {"estimand": spec["estimand"], "group_a": order[0], "group_b": order[1], "n_a": len(a), "n_b": len(b)}
            if len(a) >= 2 and len(b) >= 2:
                va, vb = float(np.var(a, ddof=1)), float(np.var(b, ddof=1))
                ma, mb = float(np.mean(a)), float(np.mean(b))
                standard = va / len(a) + vb / len(b)
                difference = ma - mb
                test.update({"mean_a": ma, "mean_b": mb, "mean_difference_a_minus_b": difference})
                if standard > 0:
                    se = math.sqrt(standard)
                    df = standard ** 2 / ((va / len(a)) ** 2 / (len(a) - 1) + (vb / len(b)) ** 2 / (len(b) - 1))
                    statistic = difference / se
                    critical = float(stats.t.ppf(0.975, df))
                    test.update({"welch_t": statistic, "df": df, "p_value_two_sided": float(2 * stats.t.sf(abs(statistic), df)), "difference_ci95": [difference - critical * se, difference + critical * se]})
                else:
                    test.update({"welch_t": None, "df": None, "p_value_two_sided": None, "difference_ci95": None, "warning": "Zero Welch variance; test not identifiable"})
                pooled_df = len(a) + len(b) - 2
                pooled_variance = ((len(a) - 1) * va + (len(b) - 1) * vb) / pooled_df
                if pooled_variance > 0:
                    correction = 1 - 3 / (4 * pooled_df - 1) if 4 * pooled_df - 1 > 0 else 1
                    test["hedges_g"] = difference / math.sqrt(pooled_variance) * correction
                else:
                    test["hedges_g"] = None
            tests[column] = test
    return {"type": "group_summary", "group_by": group_column, "group_order": order, "excluded_missing_group": excluded, "results": summaries, "welch_tests": tests}


def correlation_analysis(frame: Any, spec: dict[str, Any]) -> dict[str, Any]:
    columns = spec.get("columns") or list(frame.select_dtypes(include="number").columns)
    if len(columns) < 2 or set(columns) - set(frame.columns):
        raise PipelineError(f"Analysis {spec['id']}: at least two existing columns are required")
    numeric = frame[columns].copy()
    for column in columns:
        numeric[column] = pd_to_numeric(numeric[column], spec["id"], column)
    method = spec.get("method", "pearson")
    if method not in ("pearson", "spearman"):
        raise PipelineError("correlation method must be pearson or spearman")
    matrix = numeric.corr(method=method, min_periods=int(spec.get("min_periods", 3)))
    pair_counts = {a: {b: int(numeric[[a, b]].dropna().shape[0]) for b in columns} for a in columns}
    return {"type": "correlation", "method": method, "columns": columns, "matrix": matrix.to_dict(), "pairwise_n": pair_counts}


def histogram_analysis(frame: Any, spec: dict[str, Any]) -> dict[str, Any]:
    import numpy as np

    columns = spec.get("columns") or []
    if not columns or set(columns) - set(frame.columns):
        raise PipelineError(f"Analysis {spec['id']}: histogram columns must exist")
    results = {}
    for column in columns:
        values = pd_to_numeric(frame[column], spec["id"], column).dropna().to_numpy(dtype=float)
        bins = spec.get("bins", 10)
        counts, edges = np.histogram(values, bins=bins)
        results[column] = {"n": len(values), "excluded_missing": int(len(frame) - len(values)), "counts": counts.tolist(), "bin_edges": edges.tolist()}
    return {"type": "histogram", "results": results}


def regression_analysis(frame: Any, spec: dict[str, Any]) -> dict[str, Any]:
    import numpy as np
    from scipy import stats

    outcome = spec.get("outcome")
    predictors = spec.get("predictors") or []
    if outcome not in frame.columns or not predictors or set(predictors) - set(frame.columns):
        raise PipelineError(f"Analysis {spec['id']}: outcome and existing predictors are required")
    columns = [outcome] + predictors
    numeric = frame[columns].copy()
    for column in columns:
        numeric[column] = pd_to_numeric(numeric[column], spec["id"], column)
    used, excluded = complete_cases(numeric, columns)
    y = used[outcome].to_numpy(dtype=float)
    x_values = used[predictors].to_numpy(dtype=float)
    x = np.column_stack([np.ones(len(used)), x_values])
    n, p = x.shape
    rank = int(np.linalg.matrix_rank(x))
    if n <= p or rank != p:
        raise PipelineError(f"Analysis {spec['id']}: need n > parameters and full-rank design; n={n}, parameters={p}, rank={rank}")
    beta, _, _, _ = np.linalg.lstsq(x, y, rcond=None)
    residual = y - x @ beta
    dof = n - p
    sse = float(residual @ residual)
    centered = y - np.mean(y)
    sst = float(centered @ centered)
    sigma2 = sse / dof
    covariance = sigma2 * np.linalg.inv(x.T @ x)
    se = np.sqrt(np.diag(covariance))
    critical = float(stats.t.ppf(0.975, dof))
    coefficients = {}
    for index, name in enumerate(["intercept"] + predictors):
        t_value = float(beta[index] / se[index]) if se[index] > 0 else None
        coefficients[name] = {"estimate": float(beta[index]), "std_error": float(se[index]), "t": t_value, "p_value_two_sided": float(2 * stats.t.sf(abs(t_value), dof)) if t_value is not None else None, "ci95": [float(beta[index] - critical * se[index]), float(beta[index] + critical * se[index])]}
    return {"type": "linear_regression", "outcome": outcome, "predictors": predictors, "n_source": len(frame), "n_complete": n, "n_excluded_incomplete": excluded, "rank": rank, "residual_df": dof, "r_squared": 1 - sse / sst if sst > 0 else None, "adjusted_r_squared": 1 - (1 - (1 - sse / sst)) * (n - 1) / dof if sst > 0 else None, "residual_standard_error": math.sqrt(sigma2), "coefficients": coefficients, "caveat": "OLS associations are not causal; inspect linearity, residual variance, leverage and independence separately."}


def frequency_analysis(frame: Any, spec: dict[str, Any]) -> dict[str, Any]:
    columns = spec.get("columns") or []
    if not columns or set(columns) - set(frame.columns):
        raise PipelineError(f"Analysis {spec['id']}: frequency columns must exist")
    results = {}
    for column in columns:
        values = frame[column].map(lambda value: "<MISSING>" if value is None or (isinstance(value, float) and math.isnan(value)) or (isinstance(value, str) and not value.strip()) else str(value))
        counts = values.value_counts(sort=False)
        rows = [{"value": key, "count": int(counts[key]), "proportion": float(counts[key] / len(frame)) if len(frame) else None} for key in sorted(counts.index)]
        results[column] = rows
    return {"type": "frequency", "results": results}


def analyze_data(plan: dict[str, Any], run_dir: Path) -> tuple[list[Path], dict[str, Any], dict[str, Any], dict[str, Any]]:
    import pandas as pd

    source = run_dir / "data" / "cleaned.csv"
    frame = pd.read_csv(source, keep_default_na=False)
    dispatch = {"describe": describe_analysis, "group_summary": group_analysis, "correlation": correlation_analysis, "histogram": histogram_analysis, "linear_regression": regression_analysis, "frequency": frequency_analysis}
    results = {}
    warnings = []
    for spec in plan["analyses"]:
        results[spec["id"]] = dispatch[spec["type"]](frame, spec)
        if spec["type"] == "linear_regression":
            warnings.append(results[spec["id"]]["caveat"])
            warnings.append("Confidence intervals and p-values are model-based; verify design, independence and assumptions before interpretation.")
        elif spec["type"] in ("describe", "group_summary") and spec.get("mean_ci", False):
            warnings.append("Population mean confidence intervals are t-based and require explicit design/independence review.")
        if spec["type"] == "group_summary" and spec.get("welch", False):
            warnings.append("Welch p-values and difference intervals are model-based; verify the declared estimand, independent groups and assumptions.")
    # This is the only serialization of analysis results. Downstream steps read it.
    analysis = {"schema_version": "1.0", "analysis_id": plan["analysis_id"], "case_id": plan["case_id"], "source": {"path": "data/cleaned.csv", "sha256": sha256_file(source), "rows": len(frame), "columns": list(frame.columns)}, "analyses": results, "warnings": sorted(set(warnings))}
    output = run_dir / "analysis" / "analysis.json"
    write_json(output, analysis)
    output_schema = [{"name": key, "dtype": value["type"]} for key, value in results.items()]
    return [output], row_change(len(frame), len(frame), "Analysis consumes cleaned rows; JSON is non-tabular"), schema_change(dataframe_schema(frame), output_schema), {"analysis_specs": plan["analyses"], "serialized_once": True}


def get_analysis(analysis: dict[str, Any], analysis_id: str) -> dict[str, Any]:
    try:
        return analysis["analyses"][analysis_id]
    except KeyError as error:
        raise PipelineError(f"Analysis object lacks {analysis_id!r}") from error


def table_rows(result: dict[str, Any], kind: str, spec: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    if kind == "describe":
        if result["type"] != "describe":
            raise PipelineError("describe table requires describe analysis")
        for column, values in result["results"].items():
            rows.append({"column": column, **values})
    elif kind == "group_summary":
        if result["type"] != "group_summary":
            raise PipelineError("group_summary table requires group_summary analysis")
        for column, groups in result["results"].items():
            for group, values in groups.items():
                rows.append({"column": column, "group": group, **values})
    elif kind == "welch_tests":
        if result["type"] != "group_summary":
            raise PipelineError("welch_tests table requires group_summary analysis")
        for column, values in result["welch_tests"].items():
            rows.append({"column": column, **values})
    elif kind == "correlation":
        if result["type"] != "correlation":
            raise PipelineError("correlation table requires correlation analysis")
        for row in result["columns"]:
            for column in result["columns"]:
                rows.append({"row": row, "column": column, "correlation": result["matrix"][column][row], "pairwise_n": result["pairwise_n"][row][column]})
    elif kind == "regression_coefficients":
        if result["type"] != "linear_regression":
            raise PipelineError("regression_coefficients table requires linear_regression analysis")
        for term, values in result["coefficients"].items():
            rows.append({"term": term, **values})
    elif kind == "frequency":
        if result["type"] != "frequency":
            raise PipelineError("frequency table requires frequency analysis")
        for column, values in result["results"].items():
            for item in values:
                rows.append({"column": column, **item})
    else:
        raise PipelineError(f"Unsupported table kind {kind}")
    return rows


def flatten_csv_value(value: Any) -> Any:
    if isinstance(value, (list, dict)):
        return canonical_json(json_value(value))
    return json_value(value)


def make_tables(plan: dict[str, Any], run_dir: Path) -> tuple[list[Path], dict[str, Any], dict[str, Any], dict[str, Any]]:
    import pandas as pd

    analysis_path = run_dir / "analysis" / "analysis.json"
    analysis = read_json(analysis_path)
    outputs = []
    schemas = []
    total_rows = 0
    for spec in plan.get("tables", []):
        result = get_analysis(analysis, spec["analysis"])
        rows = table_rows(result, spec["kind"], spec)
        frame = pd.DataFrame(rows)
        output = relative_output(run_dir, spec["output"])
        write_frame(frame, output)
        outputs.append(output)
        schemas.extend(dataframe_schema(frame))
        total_rows += len(frame)
    return outputs, row_change(analysis["source"]["rows"], total_rows, "Output rows summed across tables; values read only from analysis.json"), schema_change([], schemas), {"table_specs": plan.get("tables", []), "analysis_sha256": sha256_file(analysis_path)}


def make_figures(plan: dict[str, Any], run_dir: Path) -> tuple[list[Path], dict[str, Any], dict[str, Any], dict[str, Any]]:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np

    plt.rcParams.update({"figure.dpi": 120, "savefig.dpi": 120, "font.size": 9, "axes.spines.top": False, "axes.spines.right": False})
    analysis_path = run_dir / "analysis" / "analysis.json"
    analysis = read_json(analysis_path)
    outputs = []
    for spec in plan.get("figures", []):
        result = get_analysis(analysis, spec["analysis"])
        kind = spec["kind"]
        figure, axis = plt.subplots(figsize=(float(spec.get("width", 6.4)), float(spec.get("height", 4.2))))
        if kind == "group_means":
            if result["type"] != "group_summary":
                raise PipelineError("group_means figure requires group_summary analysis")
            column = spec["column"]
            groups = result["group_order"]
            values = result["results"][column]
            means = [values[group]["mean"] for group in groups]
            axis.bar(groups, means, color="#3C78A8", alpha=0.85)
            if any("mean_ci95" in values[group] for group in groups):
                lower = [max(0.0, values[group]["mean"] - values[group]["mean_ci95"][0]) if values[group].get("mean_ci95") else 0.0 for group in groups]
                upper = [max(0.0, values[group]["mean_ci95"][1] - values[group]["mean"]) if values[group].get("mean_ci95") else 0.0 for group in groups]
                axis.errorbar(groups, means, yerr=[lower, upper], fmt="none", ecolor="#222222", capsize=4)
            axis.set_ylabel(spec.get("ylabel", column))
        elif kind == "correlation_heatmap":
            if result["type"] != "correlation":
                raise PipelineError("correlation_heatmap figure requires correlation analysis")
            columns = result["columns"]
            matrix = np.array([[result["matrix"][column][row] if result["matrix"][column][row] is not None else np.nan for column in columns] for row in columns], dtype=float)
            image = axis.imshow(matrix, vmin=-1, vmax=1, cmap="coolwarm")
            axis.set_xticks(range(len(columns)), columns, rotation=45, ha="right")
            axis.set_yticks(range(len(columns)), columns)
            for i in range(len(columns)):
                for j in range(len(columns)):
                    value = result["matrix"][columns[j]][columns[i]]
                    axis.text(j, i, "NA" if value is None else f"{value:.2f}", ha="center", va="center", fontsize=8)
            figure.colorbar(image, ax=axis, label=result["method"])
        elif kind == "histogram":
            if result["type"] != "histogram":
                raise PipelineError("histogram figure requires histogram analysis")
            column = spec["column"]
            values = result["results"][column]
            edges = np.array(values["bin_edges"], dtype=float)
            counts = np.array(values["counts"], dtype=float)
            axis.bar(edges[:-1], counts, width=np.diff(edges), align="edge", color="#3C78A8", edgecolor="white")
            axis.set_xlabel(spec.get("xlabel", column))
            axis.set_ylabel("Count")
        else:
            raise PipelineError(f"Unsupported figure kind {kind}")
        axis.set_title(spec.get("title", spec["id"]))
        figure.tight_layout()
        output = relative_output(run_dir, spec["output"])
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = output.with_name(output.name + ".tmp")
        figure.savefig(temporary, format="png", metadata={"Software": "multistep-research-analysis", "Creation Time": None})
        plt.close(figure)
        os.replace(temporary, output)
        outputs.append(output)
    return outputs, row_change(analysis["source"]["rows"], None, "Figures are non-tabular; all plotted values and annotations read from analysis.json"), schema_change([], [{"name": path.name, "dtype": "PNG"} for path in outputs]), {"figure_specs": plan.get("figures", []), "analysis_sha256": sha256_file(analysis_path)}


def format_report_value(value: Any) -> str:
    value = json_value(value)
    if value is None:
        return "not estimable"
    if isinstance(value, float):
        return f"{value:.6g}"
    if isinstance(value, list):
        return "[" + ", ".join(format_report_value(item) for item in value) + "]"
    if isinstance(value, dict):
        return canonical_json(value)
    return str(value)


def path_value(root: Any, dotted: str) -> Any:
    current = root
    for part in dotted.split("."):
        if not isinstance(current, dict) or part not in current:
            raise PipelineError(f"Report placeholder path not found: {dotted}")
        current = current[part]
    return current


def automatic_summary(analysis: dict[str, Any]) -> str:
    lines = [f"The preserved, cleaned analysis source contains {analysis['source']['rows']} rows. All numerical statements below are read from `analysis/analysis.json`."]
    for analysis_id, result in analysis["analyses"].items():
        if result["type"] == "describe":
            for column, values in result["results"].items():
                if values["n"]:
                    text = f"- `{analysis_id}` / `{column}`: n={values['n']}, mean={format_report_value(values['mean'])}, SD={format_report_value(values['sd'])}"
                    if "mean_ci95" in values:
                        text += f", mean 95% CI={format_report_value(values['mean_ci95'])}"
                    lines.append(text + ".")
        elif result["type"] == "group_summary":
            for column, groups in result["results"].items():
                observed = "; ".join(f"{group}: n={values['n']}, mean={format_report_value(values['mean'])}, SD={format_report_value(values['sd'])}" for group, values in groups.items())
                lines.append(f"- `{analysis_id}` / `{column}` observed summaries: {observed}.")
            for column, test in result["welch_tests"].items():
                if test.get("welch_t") is not None:
                    lines.append(f"- `{analysis_id}` / `{column}`: {test['group_a']} minus {test['group_b']} mean difference={format_report_value(test['mean_difference_a_minus_b'])}, 95% CI={format_report_value(test['difference_ci95'])}, Welch t={format_report_value(test['welch_t'])}, df={format_report_value(test['df'])}, two-sided p={format_report_value(test['p_value_two_sided'])}, Hedges g={format_report_value(test.get('hedges_g'))}.")
        elif result["type"] == "linear_regression":
            lines.append(f"- `{analysis_id}`: OLS complete-case n={result['n_complete']}, R²={format_report_value(result['r_squared'])}, residual df={result['residual_df']}; coefficients are tabulated from the same result object.")
        elif result["type"] == "correlation":
            lines.append(f"- `{analysis_id}`: {result['method']} correlations use pairwise complete observations; pair-specific n is in the exported table.")
        elif result["type"] == "histogram":
            for column, values in result["results"].items():
                lines.append(f"- `{analysis_id}` / `{column}`: histogram n={values['n']}, excluded missing={values['excluded_missing']}.")
        elif result["type"] == "frequency":
            lines.append(f"- `{analysis_id}`: category counts and proportions are available in the linked frequency table.")
    if analysis["warnings"]:
        lines.append("\n## Uncertainty and interpretation limits\n")
        lines.extend(f"- {warning}" for warning in analysis["warnings"])
    return "\n".join(lines)


def make_report(plan: dict[str, Any], plan_path: Path, run_dir: Path) -> tuple[list[Path], dict[str, Any], dict[str, Any], dict[str, Any]]:
    analysis_path = run_dir / "analysis" / "analysis.json"
    analysis = read_json(analysis_path)
    template_path = resolve_input(plan_path, plan["report"]["template"])
    template = template_path.read_text(encoding="utf-8")
    replacements = {"title": plan["report"].get("title", plan["analysis_id"]), "case_id": plan["case_id"], "auto_summary": automatic_summary(analysis), "analysis_sha256": sha256_file(analysis_path), "cleaned_sha256": analysis["source"]["sha256"]}

    def replace(match: re.Match[str]) -> str:
        token = match.group(1).strip()
        if token in replacements:
            return str(replacements[token])
        if token.startswith("analysis."):
            return format_report_value(path_value(analysis, token[len("analysis."):]))
        raise PipelineError(f"Unknown report placeholder: {token}")

    rendered = re.sub(r"\{\{\s*([^{}]+?)\s*\}\}", replace, template)
    if "{{" in rendered or "}}" in rendered:
        raise PipelineError("Unresolved report placeholder braces")
    output = run_dir / "report.md"
    atomic_bytes(output, rendered.encode("utf-8"))
    return [output], row_change(analysis["source"]["rows"], None, "Narrative is non-tabular and populated only from analysis.json"), schema_change([], [{"name": "report.md", "dtype": "Markdown UTF-8"}]), {"template": str(template_path), "template_sha256": sha256_file(template_path), "analysis_sha256": sha256_file(analysis_path)}


def artifact_hashes(run_dir: Path, paths: list[Path]) -> dict[str, str]:
    return {str(path.relative_to(run_dir)): sha256_file(path) for path in paths}


def checkpoint_path(run_dir: Path, step: str) -> Path:
    return run_dir / "checkpoints" / f"{STEPS.index(step) + 1:02d}_{step}.json"


def result_artifacts(plan: dict[str, Any], run_dir: Path) -> dict[str, str]:
    candidates = ["plan.json", "manifest.json", "data/imported.csv", "data/aligned.csv", "data/cleaned.csv", "analysis/analysis.json", "provenance/import_query.json", "provenance/cleaning.json", "report.md"]
    candidates += [spec["output"] for spec in plan.get("tables", []) + plan.get("figures", [])]
    return {item: item for item in candidates if (run_dir / item).is_file()}


def write_result(plan: dict[str, Any], run_dir: Path, status: str, errors: list[dict[str, Any]]) -> None:
    analysis_path = run_dir / "analysis" / "analysis.json"
    analysis = read_json(analysis_path) if analysis_path.is_file() else {}
    cleaning_path = run_dir / "provenance" / "cleaning.json"
    changes = read_json(cleaning_path)["rules"] if cleaning_path.is_file() else []
    provenance_path = run_dir / "provenance" / "import_query.json"
    sources = [read_json(provenance_path)] if provenance_path.is_file() else []
    uncertainty = analysis.get("warnings", []) if analysis else []
    if status != "succeeded":
        uncertainty = uncertainty + ["Results are partial or unavailable; inspect status, errors and completed checkpoints."]
    result = {
        "case_id": plan["case_id"],
        "status": status,
        "pipeline_version": PIPELINE_VERSION,
        "sources": sources,
        "evidence": {"analysis": "analysis/analysis.json" if analysis else None, "checkpoints": [str(path.relative_to(run_dir)) for path in sorted((run_dir / "checkpoints").glob("*.json"))]},
        "uncertainty": uncertainty,
        "changes": changes,
        "errors": errors,
        "artifacts": result_artifacts(plan, run_dir),
    }
    write_json(run_dir / "result.json", result)


def write_manifest(run_dir: Path, manifest: dict[str, Any]) -> None:
    write_json(run_dir / "manifest.json", manifest)


def run_pipeline(plan_path: Path, run_dir: Path, resume: bool, stop_after: str | None) -> None:
    require_capabilities()
    import numpy as np

    random.seed(0)
    np.random.seed(0)
    plan_path = plan_path.resolve()
    plan = read_json(plan_path)
    if not isinstance(plan, dict):
        raise PipelineError("Plan root must be an object")
    validate_plan(plan, plan_path)
    plan_hash = sha256_bytes(canonical_json(plan).encode("utf-8"))
    run_dir = run_dir.resolve()
    if run_dir.exists() and any(run_dir.iterdir()) and not resume:
        raise PipelineError(f"Run directory is not empty; choose a new directory or use --resume: {run_dir}")
    run_dir.mkdir(parents=True, exist_ok=True)
    stored_plan = run_dir / "plan.json"
    if resume and stored_plan.exists():
        if read_json(stored_plan) != plan:
            raise PipelineError("Resume plan differs from stored plan; create a new run for changed specifications")
    write_json(stored_plan, plan)
    if resume and (run_dir / "manifest.json").exists():
        manifest = read_json(run_dir / "manifest.json")
        if manifest.get("plan_sha256") != plan_hash:
            raise PipelineError("Resume plan hash mismatch")
    else:
        manifest = {"pipeline_version": PIPELINE_VERSION, "plan_sha256": plan_hash, "case_id": plan["case_id"], "status": "running", "current_step": None, "steps": {}, "errors": [], "seed": 0, "command": [Path(sys.argv[0]).name] + sys.argv[1:], "versions": {"python": platform.python_version(), "numpy": np.__version__}}
    manifest["status"] = "running"
    manifest["errors"] = []
    write_manifest(run_dir, manifest)
    write_result(plan, run_dir, "running", [])
    errors: list[dict[str, Any]] = []
    operations = {
        "import": lambda: import_data(plan, plan_path, run_dir),
        "align": lambda: align_data(plan, run_dir),
        "clean": lambda: clean_data(plan, run_dir),
        "analyze": lambda: analyze_data(plan, run_dir),
        "tables": lambda: make_tables(plan, run_dir),
        "figures": lambda: make_figures(plan, run_dir),
        "report": lambda: make_report(plan, plan_path, run_dir),
    }
    specifications = {
        "import": {"input": plan["input"]},
        "align": {"alignment": plan.get("alignment", {}), "data_dictionary": plan.get("data_dictionary", {})},
        "clean": {"cleaning": plan.get("cleaning", [])},
        "analyze": {"analyses": plan["analyses"]},
        "tables": {"tables": plan.get("tables", [])},
        "figures": {"figures": plan.get("figures", [])},
        "report": {"report": plan["report"]},
    }
    for step in STEPS:
        cp_path = checkpoint_path(run_dir, step)
        if resume and cp_path.exists():
            checkpoint = read_json(cp_path)
            if checkpoint.get("status") == "succeeded" and checkpoint.get("plan_sha256") == plan_hash:
                for relative, expected in checkpoint.get("output_hashes", {}).items():
                    path = run_dir / relative
                    if not path.is_file() or sha256_file(path) != expected:
                        raise PipelineError(f"Checkpoint output mismatch during resume: {relative}")
                manifest["steps"][step] = "succeeded"
                write_manifest(run_dir, manifest)
                if stop_after == step:
                    break
                continue
        manifest["current_step"] = step
        write_manifest(run_dir, manifest)
        input_candidates = [stored_plan]
        if step != "import":
            previous = STEPS[STEPS.index(step) - 1]
            previous_cp = read_json(checkpoint_path(run_dir, previous))
            input_candidates += [run_dir / path for path in previous_cp.get("output_hashes", {})]
        if step in ("tables", "figures", "report"):
            input_candidates.append(run_dir / "analysis" / "analysis.json")
        input_hashes = {str(path.relative_to(run_dir)): sha256_file(path) for path in input_candidates if path.is_file()}
        if step == "import":
            original = resolve_input(plan_path, plan["input"]["path"])
            if original.is_file():
                input_hashes["external_input"] = sha256_file(original)
        if step == "report":
            input_hashes["external_report_template"] = sha256_file(resolve_input(plan_path, plan["report"]["template"]))
        try:
            outputs, rows, schemas, rules = operations[step]()
            checkpoint = {"step": step, "status": "succeeded", "plan_sha256": plan_hash, "input_hashes": input_hashes, "output_hashes": artifact_hashes(run_dir, outputs), "rows": rows, "schema": schemas, "rules": rules, "errors": []}
            write_json(cp_path, checkpoint)
            manifest["steps"][step] = "succeeded"
            write_manifest(run_dir, manifest)
        except Exception as error:
            detail = {"step": step, "type": type(error).__name__, "message": str(error)}
            errors = [detail]
            failed = {"step": step, "status": "failed", "plan_sha256": plan_hash, "input_hashes": input_hashes, "output_hashes": {}, "rows": row_change(None, None, "Step failed"), "schema": schema_change([], []), "rules": specifications[step], "errors": errors}
            write_json(cp_path, failed)
            manifest["steps"][step] = "failed"
            manifest["status"] = "failed"
            manifest["errors"] = errors
            write_manifest(run_dir, manifest)
            write_result(plan, run_dir, "failed", errors)
            raise PipelineError(f"Step {step} failed: {error}") from error
        if stop_after == step:
            break
    if stop_after:
        completed = manifest["steps"].get(stop_after) == "succeeded"
        if not completed:
            raise PipelineError(f"--stop-after step did not complete: {stop_after}")
        manifest["status"] = "paused"
        manifest["current_step"] = stop_after
        write_manifest(run_dir, manifest)
        write_result(plan, run_dir, "paused", [])
        return
    manifest["status"] = "succeeded"
    manifest["current_step"] = "report"
    write_manifest(run_dir, manifest)
    write_result(plan, run_dir, "succeeded", [])


def verify_run(run_dir: Path) -> dict[str, Any]:
    run_dir = run_dir.resolve()
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.is_file():
        raise PipelineError("manifest.json is missing")
    manifest = read_json(manifest_path)
    if manifest.get("status") != "succeeded":
        raise PipelineError(f"Run status is not succeeded: {manifest.get('status')}")
    plan = read_json(run_dir / "plan.json")
    if sha256_bytes(canonical_json(plan).encode("utf-8")) != manifest.get("plan_sha256"):
        raise PipelineError("Plan hash mismatch")
    checked = []
    for step in STEPS:
        cp_path = checkpoint_path(run_dir, step)
        checkpoint = read_json(cp_path)
        if checkpoint.get("status") != "succeeded" or checkpoint.get("plan_sha256") != manifest["plan_sha256"]:
            raise PipelineError(f"Checkpoint is not successfully completed: {step}")
        for relative, expected in checkpoint.get("output_hashes", {}).items():
            path = run_dir / relative
            if not path.is_file():
                raise PipelineError(f"Missing checkpoint artifact: {relative}")
            actual = sha256_file(path)
            if actual != expected:
                raise PipelineError(f"Hash mismatch for {relative}: expected {expected}, got {actual}")
            checked.append(relative)
        for field in ("input_hashes", "output_hashes", "rows", "schema", "rules", "errors"):
            if field not in checkpoint:
                raise PipelineError(f"Checkpoint {step} lacks {field}")
    result = read_json(run_dir / "result.json")
    if result.get("case_id") != plan.get("case_id"):
        raise PipelineError("result.json case_id mismatch")
    for relative in result.get("artifacts", {}).values():
        if not (run_dir / relative).is_file():
            raise PipelineError(f"result.json references missing artifact: {relative}")
    analysis = read_json(run_dir / "analysis" / "analysis.json")
    if sha256_file(run_dir / analysis["source"]["path"]) != analysis["source"]["sha256"]:
        raise PipelineError("Cleaned-data hash in analysis object does not match")
    return {"status": "verified", "case_id": plan["case_id"], "steps": list(STEPS), "artifacts_hashed": len(set(checked)), "analysis_sha256": sha256_file(run_dir / "analysis" / "analysis.json")}


def preserve_early_failure(plan_path: Path, run_dir: Path, error: Exception) -> None:
    """Retain a known case ID when validation fails before the pipeline can start."""
    try:
        candidate = read_json(plan_path.resolve())
        case_id = candidate.get("case_id") if isinstance(candidate, dict) else None
        destination = run_dir.resolve() / "result.json"
        if not isinstance(case_id, str) or not case_id or destination.exists():
            return
        destination.parent.mkdir(parents=True, exist_ok=True)
        write_json(destination, {
            "case_id": case_id, "status": "failed", "pipeline_version": PIPELINE_VERSION,
            "sources": [], "evidence": {"analysis": None, "checkpoints": []},
            "uncertainty": ["Validation failed before pipeline execution; no analysis result is available."],
            "changes": [], "errors": [{"step": "plan_validation", "type": type(error).__name__, "message": str(error)}],
            "artifacts": {},
        })
    except Exception:
        # Preserve the original loud failure if no safe early result can be written.
        return


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    subparsers = parser.add_subparsers(dest="command", required=True)
    run_parser = subparsers.add_parser("run", help="Execute or resume a plan")
    run_parser.add_argument("--plan", required=True, type=Path, help="Explicit plan/spec JSON")
    run_parser.add_argument("--run-dir", required=True, type=Path, help="New output directory, or existing with --resume")
    run_parser.add_argument("--resume", action="store_true", help="Reuse valid successful checkpoints and rerun incomplete steps")
    run_parser.add_argument("--stop-after", choices=STEPS, help="Intentionally pause after this successful step for later --resume")
    verify_parser = subparsers.add_parser("verify", help="Verify status, checkpoint artifact hashes and result references")
    verify_parser.add_argument("--run-dir", required=True, type=Path)
    arguments = parser.parse_args(argv)
    try:
        if arguments.command == "run":
            run_pipeline(arguments.plan, arguments.run_dir, arguments.resume, arguments.stop_after)
            print(canonical_json({"status": "paused" if arguments.stop_after else "succeeded", "run_dir": str(arguments.run_dir.resolve())}))
        else:
            print(canonical_json(verify_run(arguments.run_dir)))
        return 0
    except Exception as error:
        if arguments.command == "run":
            preserve_early_failure(arguments.plan, arguments.run_dir, error)
        print(f"ERROR: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
