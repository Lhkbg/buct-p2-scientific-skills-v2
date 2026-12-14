#!/usr/bin/env python3
"""Deterministic, rule-driven CSV cleaning without imputation.

Standard library only. See references/rules.md for the rule contract.
Exit 0: outputs written (QC issues may remain); 2: input/rule/IO failure;
3: processing failure; 5: --fail-on-error found error-severity QC issues.
"""
from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import io
import json
import os
import platform
import re
import sys
import tempfile
import unicodedata
from collections import Counter, OrderedDict
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path

SCHEMA_VERSION = "1.0"
STATUSES = (
    "valid", "valid_text", "true_zero", "missing", "not_detected",
    "below_limit", "above_limit", "invalid_storage", "invalid_unit",
    "not_applicable",
)
NONVALUE = {
    "missing", "not_detected", "below_limit", "above_limit",
    "invalid_storage", "invalid_unit", "not_applicable",
}
DEFAULT_TOKENS = {
    "missing_tokens": ["", "NA", "N/A", "null"],
    "not_detected_tokens": ["ND", "N.D.", "not detected"],
    "below_limit_tokens": ["<LOD", "<LOQ", "BD", "below limit"],
    "above_limit_tokens": [">ULOQ", "above limit"],
    "invalid_tokens": ["#VALUE!", "#REF!", "#DIV/0!", "#NUM!", "#NAME?"],
    "not_applicable_tokens": ["not applicable"],
}
TOKEN_STATUS = {
    "missing_tokens": "missing",
    "not_detected_tokens": "not_detected",
    "below_limit_tokens": "below_limit",
    "above_limit_tokens": "above_limit",
    "invalid_tokens": "invalid_storage",
    "not_applicable_tokens": "not_applicable",
}
NUMBER_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
QUALIFIER_PREFIX_RE = re.compile(r"^\s*(<=|>=|<|>|≤|≥)\s*(.+?)\s*$")
ROUNDING_MODES = {
    "ROUND_CEILING", "ROUND_DOWN", "ROUND_FLOOR", "ROUND_HALF_DOWN",
    "ROUND_HALF_EVEN", "ROUND_HALF_UP", "ROUND_UP", "ROUND_05UP",
}
CORE_FILES = (
    "cleaned.csv", "raw_values.csv", "observations.csv", "change_log.csv",
    "issues.csv", "duplicates.csv", "quality_report.json",
)


class CleanError(Exception):
    """Expected input, rule, or processing failure."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def json_bytes(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def atomic_bytes(path: Path, data: bytes) -> None:
    try:
        fd, tmp_name = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
    except OSError as exc:
        raise CleanError(f"cannot write {path}: {exc}") from exc


def write_json(path: Path, value: object) -> None:
    atomic_bytes(path, json_bytes(value))


def write_csv(path: Path, fieldnames: list[str], rows: list[dict]) -> None:
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=fieldnames, extrasaction="raise", lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({name: row.get(name, "") for name in fieldnames})
    atomic_bytes(path, buffer.getvalue().encode("utf-8"))


def read_json_strict(path: Path) -> dict:
    def pairs_hook(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise CleanError(f"duplicate JSON key in {path}: {key}")
            result[key] = value
        return result

    try:
        with path.open("r", encoding="utf-8") as handle:
            value = json.load(handle, object_pairs_hook=pairs_hook)
    except CleanError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CleanError(f"cannot read JSON rules {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise CleanError("rules root must be a JSON object")
    return value


def require(condition: bool, message: str) -> None:
    if not condition:
        raise CleanError(message)


def decimal_value(value: object, label: str) -> Decimal:
    require(isinstance(value, (str, int)) and not isinstance(value, bool), f"{label} must be a decimal string")
    text = str(value)
    require(bool(NUMBER_RE.match(text)), f"{label} is not a finite decimal: {text!r}")
    try:
        result = Decimal(text)
    except InvalidOperation as exc:
        raise CleanError(f"invalid decimal for {label}: {text}") from exc
    require(result.is_finite(), f"{label} must be finite")
    return result


def validate_rules(original: dict) -> dict:
    rules = copy.deepcopy(original)
    require(rules.get("schema_version") == SCHEMA_VERSION, "rules.schema_version must be '1.0'")
    allowed_top = {"schema_version", "description", "aggregate_transcription", "workorder", "input", "tokens", "fields", "extra_fields", "keys", "duplicates"}
    unknown = set(rules) - allowed_top
    require(not unknown, f"unknown top-level rule keys: {sorted(unknown)}")
    default_order = ["decode", "parse", "normalize", "classify", "convert_units", "precision", "qc", "duplicates", "export"]
    rules.setdefault("workorder", default_order)
    require(rules["workorder"] == default_order, "workorder must list the documented deterministic phases exactly")
    rules.setdefault("aggregate_transcription", False)
    require(isinstance(rules["aggregate_transcription"], bool), "aggregate_transcription must be Boolean")
    inp = rules.setdefault("input", {})
    require(isinstance(inp, dict), "input must be an object")
    unknown = set(inp) - {"encoding", "encoding_candidates", "delimiter", "malformed_rows"}
    require(not unknown, f"unknown input rule keys: {sorted(unknown)}")
    inp.setdefault("encoding", "utf-8-sig")
    inp.setdefault("encoding_candidates", ["utf-8-sig", "utf-8", "gb18030"])
    inp.setdefault("delimiter", ",")
    inp.setdefault("malformed_rows", "error")
    require(inp["malformed_rows"] in {"error", "pad"}, "input.malformed_rows must be error or pad")
    require(isinstance(inp["encoding"], str) and inp["encoding"], "input.encoding must be a nonempty string")
    require(isinstance(inp["encoding_candidates"], list) and all(isinstance(x, str) and x for x in inp["encoding_candidates"]), "encoding_candidates must be nonempty strings")
    require(inp["delimiter"] == "auto" or (isinstance(inp["delimiter"], str) and len(inp["delimiter"]) == 1), "delimiter must be one character or auto")
    require(isinstance(rules.get("tokens", {}), dict), "tokens must be an object")
    tokens = rules.setdefault("tokens", {})
    for category, defaults in DEFAULT_TOKENS.items():
        tokens.setdefault(category, defaults)
        require(isinstance(tokens[category], list) and all(isinstance(x, str) for x in tokens[category]), f"tokens.{category} must be a string array")
    require(set(tokens) <= set(DEFAULT_TOKENS), "unknown token category")
    rules.setdefault("extra_fields", "preserve")
    require(rules["extra_fields"] in {"preserve", "drop"}, "extra_fields must be preserve or drop")
    fields = rules.setdefault("fields", {})
    require(isinstance(fields, dict), "fields must be an object")
    sources = set()
    generated = {"__source_row"}
    for output_name, field in fields.items():
        require(bool(re.match(r"^[A-Za-z][A-Za-z0-9_.-]*$", output_name)), f"invalid output field name: {output_name!r}")
        require(isinstance(field, dict), f"field {output_name} must be an object")
        allowed = {"source", "type", "description", "semantic_role", "required", "trim", "unicode_normalize", "tokens", "unit", "unit_field", "target_unit", "unit_conversions", "decimal_places", "significant_figures", "rounding", "min", "max", "out_of_range_severity", "allowed_values", "casefold", "decimal_separator", "thousands_separator"}
        unknown = set(field) - allowed
        require(not unknown, f"field {output_name}: unknown keys {sorted(unknown)}")
        field.setdefault("source", output_name)
        field.setdefault("type", "string")
        require(field["type"] in {"decimal", "integer", "string", "categorical"}, f"field {output_name}: unsupported type")
        require(isinstance(field["source"], str) and field["source"], f"field {output_name}: source must be nonempty")
        require(field["source"] not in sources, f"source field mapped more than once: {field['source']}")
        sources.add(field["source"])
        field.setdefault("required", False)
        field.setdefault("trim", True)
        field.setdefault("unicode_normalize", None)
        require(isinstance(field["required"], bool) and isinstance(field["trim"], bool), f"field {output_name}: required/trim must be Boolean")
        require(field["unicode_normalize"] in {None, "NFC", "NFKC"}, f"field {output_name}: unicode_normalize must be null, NFC, or NFKC")
        field.setdefault("tokens", {})
        require(isinstance(field["tokens"], dict) and set(field["tokens"]) <= set(DEFAULT_TOKENS), f"field {output_name}: invalid tokens")
        merged_tokens = {}
        for category in DEFAULT_TOKENS:
            extra = field["tokens"].get(category, [])
            require(isinstance(extra, list) and all(isinstance(x, str) for x in extra), f"field {output_name}: {category} must be strings")
            merged_tokens[category] = list(dict.fromkeys(tokens[category] + extra))
        field["_tokens"] = merged_tokens
        folded = {}
        for category, values in merged_tokens.items():
            for token in values:
                key = token.strip().casefold()
                if key in folded and folded[key] != category:
                    raise CleanError(f"field {output_name}: ambiguous token {token!r} in {folded[key]} and {category}")
                folded[key] = category
        field["_token_map"] = folded
        field.setdefault("decimal_separator", ".")
        field.setdefault("thousands_separator", None)
        require(field["decimal_separator"] in {".", ","}, f"field {output_name}: decimal_separator must be . or ,")
        require(field["thousands_separator"] in {None, ",", "."}, f"field {output_name}: invalid thousands_separator")
        require(field["decimal_separator"] != field["thousands_separator"], f"field {output_name}: decimal and thousands separators differ required")
        field.setdefault("rounding", "ROUND_HALF_EVEN")
        require(field["rounding"] in ROUNDING_MODES, f"field {output_name}: unsupported rounding")
        require(not ("decimal_places" in field and "significant_figures" in field), f"field {output_name}: choose decimal_places or significant_figures")
        if "decimal_places" in field:
            require(isinstance(field["decimal_places"], int) and not isinstance(field["decimal_places"], bool) and 0 <= field["decimal_places"] <= 30, f"field {output_name}: decimal_places must be 0..30")
        if "significant_figures" in field:
            require(isinstance(field["significant_figures"], int) and not isinstance(field["significant_figures"], bool) and 1 <= field["significant_figures"] <= 30, f"field {output_name}: significant_figures must be 1..30")
        if field["type"] in {"decimal", "integer"}:
            require(not ("unit" in field and "unit_field" in field), f"field {output_name}: unit and unit_field are mutually exclusive")
            field.setdefault("unit_conversions", {})
            require(isinstance(field["unit_conversions"], dict), f"field {output_name}: unit_conversions must be an object")
            for unit, conversion in field["unit_conversions"].items():
                require(isinstance(unit, str) and unit and isinstance(conversion, dict) and set(conversion) <= {"factor", "offset"}, f"field {output_name}: invalid conversion for {unit!r}")
                require("factor" in conversion, f"field {output_name}: conversion factor missing for {unit}")
                factor = decimal_value(conversion["factor"], f"{output_name} factor")
                require(factor != 0, f"field {output_name}: zero conversion factor not allowed")
                conversion["factor"] = str(factor)
                conversion["offset"] = str(decimal_value(conversion.get("offset", "0"), f"{output_name} offset"))
            if "target_unit" in field:
                require(isinstance(field["target_unit"], str) and field["target_unit"], f"field {output_name}: target_unit must be nonempty")
            for bound in ("min", "max"):
                if bound in field:
                    field[bound] = str(decimal_value(field[bound], f"{output_name}.{bound}"))
            if "min" in field and "max" in field:
                require(Decimal(field["min"]) <= Decimal(field["max"]), f"field {output_name}: min exceeds max")
            field.setdefault("out_of_range_severity", "warning")
            require(field["out_of_range_severity"] in {"warning", "error"}, f"field {output_name}: invalid range severity")
        else:
            for key in ("unit", "unit_field", "target_unit", "unit_conversions", "decimal_places", "significant_figures", "min", "max"):
                require(key not in field, f"field {output_name}: {key} only applies to numeric fields")
        if field["type"] == "categorical":
            require(isinstance(field.get("allowed_values"), list) and all(isinstance(x, str) for x in field["allowed_values"]), f"field {output_name}: categorical allowed_values required")
            field.setdefault("casefold", True)
            require(isinstance(field["casefold"], bool), f"field {output_name}: casefold must be Boolean")
        generated.update({output_name, output_name + "__qc_status", output_name + "__qualifier", output_name + "__limit_value"})
    require(len(generated) == 1 + 4 * len(fields), "output or generated QC field name collision")
    keys = rules.setdefault("keys", {})
    require(isinstance(keys, dict) and set(keys) <= {"primary"}, "keys only supports primary")
    keys.setdefault("primary", [])
    require(isinstance(keys["primary"], list) and all(x in fields for x in keys["primary"]), "primary keys must name mapped fields")
    duplicates = rules.setdefault("duplicates", {})
    require(isinstance(duplicates, dict) and set(duplicates) <= {"retention", "near"}, "invalid duplicates rules")
    duplicates.setdefault("retention", "keep_all")
    require(duplicates["retention"] in {"keep_all", "first", "last"}, "duplicates.retention must be keep_all, first, or last")
    near = duplicates.setdefault("near", {})
    require(isinstance(near, dict) and set(near) <= {"keys", "compare_fields", "numeric_tolerances", "text_casefold", "match_missing"}, "invalid near duplicate rules")
    near.setdefault("keys", [])
    near.setdefault("compare_fields", [])
    near.setdefault("numeric_tolerances", {})
    near.setdefault("text_casefold", True)
    near.setdefault("match_missing", False)
    require(isinstance(near["keys"], list) and all(x in fields for x in near["keys"]), "near.keys must name mapped fields")
    require(isinstance(near["compare_fields"], list) and all(x in fields for x in near["compare_fields"]), "near.compare_fields must name mapped fields")
    require(not near["keys"] or near["compare_fields"], "near duplicate compare_fields required when near.keys are declared")
    require(isinstance(near["numeric_tolerances"], dict), "numeric_tolerances must be an object")
    for name, tolerance in near["numeric_tolerances"].items():
        require(name in near["compare_fields"] and fields[name]["type"] in {"decimal", "integer"}, "numeric tolerance names a nonnumeric or undeclared field")
        near["numeric_tolerances"][name] = str(decimal_value(tolerance, f"near tolerance {name}"))
        require(Decimal(near["numeric_tolerances"][name]) >= 0, "near tolerance cannot be negative")
    require(isinstance(near["text_casefold"], bool) and isinstance(near["match_missing"], bool), "near text_casefold/match_missing must be Boolean")
    return rules


def decode_input(path: Path, inp: dict) -> tuple[str, str]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise CleanError(f"cannot read input {path}: {exc}") from exc
    encoding = inp["encoding"]
    candidates = inp["encoding_candidates"] if encoding == "auto" else [encoding]
    failures = []
    for candidate in candidates:
        try:
            return raw.decode(candidate, errors="strict"), candidate
        except (UnicodeError, LookupError) as exc:
            failures.append(f"{candidate}: {exc}")
    raise CleanError("strict decoding failed; specify input.encoding explicitly; " + " | ".join(failures))


def parse_csv(text: str, inp: dict, dataset_issues: list[dict]) -> tuple[list[str], list[dict], str]:
    delimiter = inp["delimiter"]
    if delimiter == "auto":
        try:
            delimiter = csv.Sniffer().sniff(text[:65536], delimiters=",\t;|").delimiter
        except csv.Error as exc:
            raise CleanError(f"delimiter auto-detection failed; specify input.delimiter: {exc}") from exc
        dataset_issues.append({"severity": "info", "scope": "dataset", "source_row": "", "field": "", "code": "delimiter_selected", "message": f"deterministic sniff selected {delimiter!r}", "raw_value": "", "evidence": {}, "resolution": "recorded in manifest"})
    try:
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
        try:
            header = next(reader)
        except StopIteration:
            raise CleanError("input CSV is empty and has no header")
        require(header and all(name != "" for name in header), "CSV header contains an empty name")
        require(len(set(header)) == len(header), "CSV header contains duplicate names")
        records = []
        for values in reader:
            records.append({"source_row": len(records) + 1, "source_line": reader.line_num, "values": values})
    except csv.Error as exc:
        raise CleanError(f"malformed CSV near line {getattr(locals().get('reader', None), 'line_num', '?')}: {exc}") from exc
    max_columns = max([len(header)] + [len(record["values"]) for record in records])
    if max_columns > len(header):
        if inp["malformed_rows"] == "error":
            bad = next(record for record in records if len(record["values"]) > len(header))
            raise CleanError(f"row {bad['source_row']} has more fields than header; use malformed_rows=pad only with explicit review")
        header = header + [f"__extra_{i}" for i in range(1, max_columns - len(header) + 1)]
    normalized = []
    for record in records:
        values = record["values"]
        if len(values) != len(header):
            if inp["malformed_rows"] == "error":
                raise CleanError(f"row {record['source_row']} has {len(values)} fields, expected {len(header)}")
            dataset_issues.append({"severity": "warning", "scope": "row", "source_row": record["source_row"], "field": "", "code": "malformed_row_padded", "message": f"field count {len(values)} padded/truncated to {len(header)}", "raw_value": "", "evidence": {"source_line": record["source_line"]}, "resolution": "missing cells remain missing; extra columns named __extra_N"})
        padded = list(values[:len(header)]) + [""] * max(0, len(header) - len(values))
        record["raw"] = dict(zip(header, padded))
        normalized.append(record)
    return header, normalized, delimiter


def normalize_number_text(text: str, field: dict) -> str:
    thousands = field["thousands_separator"]
    decimal = field["decimal_separator"]
    if thousands:
        text = text.replace(thousands, "")
    if decimal != ".":
        text = text.replace(decimal, ".")
    return text


def round_decimal(value: Decimal, field: dict) -> Decimal:
    with localcontext() as context:
        context.prec = 100
        if "decimal_places" in field:
            quantum = Decimal(1).scaleb(-field["decimal_places"])
        elif "significant_figures" in field:
            digits = field["significant_figures"]
            exponent = value.adjusted() - digits + 1 if value != 0 else -digits + 1
            quantum = Decimal(1).scaleb(exponent)
        else:
            return value
        return value.quantize(quantum, rounding=field["rounding"])


def format_decimal(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        # Keep zeros required by explicit precision, but Decimal's exponent tells us
        # whether they are significant; no precision is canonicalized by normalize().
        pass
    return "0" if value == 0 and text.startswith("-") else text


class Run:
    def __init__(self, rules: dict, header: list[str], records: list[dict], dataset_issues: list[dict]):
        self.rules = rules
        self.fields = rules["fields"]
        self.header = header
        self.records = records
        self.dataset_issues = dataset_issues
        self.issues = list(dataset_issues)
        self.changes = []
        self.duplicate_rows = []
        self.raw_rows = []
        self.observations = []
        self.mapped_sources = {field["source"] for field in self.fields.values()}
        self.extras = [name for name in header if name not in self.mapped_sources] if rules["extra_fields"] == "preserve" else []
        for record in records:
            for name in header:
                self.raw_rows.append({"source_row": record["source_row"], "source_line": record["source_line"], "field": name, "raw_value": record["raw"].get(name, "")})

    def issue(self, severity: str, scope: str, source_row, field: str, code: str, message: str, raw_value="", evidence=None, resolution=""):
        self.issues.append({"severity": severity, "scope": scope, "source_row": source_row, "field": field, "code": code, "message": message, "raw_value": raw_value, "evidence": evidence or {}, "resolution": resolution})

    def change(self, record: dict, field: str, kind: str, raw: str, new: str, rule: str, detail: str, unit_from="", unit_to=""):
        self.changes.append({"source_row": record["source_row"], "source_line": record["source_line"], "field": field, "change_type": kind, "raw_value": raw, "cleaned_value": new, "unit_from": unit_from, "unit_to": unit_to, "rule": rule, "detail": detail})

    def convert(self, value: Decimal, field_name: str, source_unit: str) -> tuple[Decimal, str, str, str]:
        field = self.fields[field_name]
        target = field.get("target_unit", "")
        if not target:
            return value, source_unit, "", ""
        if source_unit == target and source_unit not in field["unit_conversions"]:
            return value, source_unit, "1", "0"
        if not source_unit or source_unit not in field["unit_conversions"]:
            raise CleanError(f"unknown unit {source_unit!r}")
        conversion = field["unit_conversions"][source_unit]
        factor = Decimal(conversion["factor"])
        offset = Decimal(conversion["offset"])
        with localcontext() as context:
            context.prec = 80
            return value * factor + offset, target, str(factor), str(offset)

    def process_field(self, record: dict, output_name: str) -> None:
        field = self.fields[output_name]
        raw = record["raw"].get(field["source"], "")
        working = raw.strip() if field["trim"] else raw
        change_types = []
        if working != raw:
            change_types.append("trim")
        if field["unicode_normalize"]:
            normalized = unicodedata.normalize(field["unicode_normalize"], working)
            if normalized != working:
                change_types.append("unicode_normalize")
            working = normalized
        token_category = field["_token_map"].get(working.strip().casefold())
        status = TOKEN_STATUS[token_category] if token_category else None
        cleaned = ""
        qualifier = ""
        limit_value = ""
        source_unit = ""
        target_unit = field.get("target_unit", "")
        if field["type"] in {"decimal", "integer"}:
            source_unit = field.get("unit", "")
            if field.get("unit_field"):
                source_unit = record["raw"].get(field["unit_field"], "").strip()
        factor = ""
        offset = ""
        numeric = None
        error_code = None
        if token_category == "invalid_tokens":
            error_code = "declared_invalid_storage"
        if status is None and field["type"] in {"decimal", "integer"}:
            number_text = working
            match = QUALIFIER_PREFIX_RE.match(working)
            if match:
                qualifier = match.group(1)
                number_text = match.group(2)
                status = "below_limit" if qualifier in {"<", "<=", "≤"} else "above_limit"
                change_types.append("qualifier_extract")
            number_text = normalize_number_text(number_text.strip(), field)
            if not NUMBER_RE.match(number_text):
                raw_status = status or "invalid_storage"
                status = "invalid_storage" if raw_status == "invalid_storage" else raw_status
                error_code = "invalid_numeric_storage"
            else:
                try:
                    numeric = Decimal(number_text)
                    if not numeric.is_finite():
                        raise InvalidOperation
                except InvalidOperation:
                    status = "invalid_storage"
                    error_code = "invalid_numeric_storage"
                if numeric is not None:
                    raw_zero = numeric == 0 and not qualifier
                    try:
                        converted, target_unit, factor, offset = self.convert(numeric, output_name, source_unit)
                        if field["type"] == "integer" and converted != converted.to_integral_value():
                            status = "invalid_storage"
                            error_code = "non_integer_result"
                        else:
                            rounded = round_decimal(converted, field)
                            formatted = format_decimal(rounded)
                            if qualifier:
                                # A reporting precision suitable for measurements can
                                # erase a small LOD. Keep the converted limit unrounded.
                                limit_value = format_decimal(converted)
                                formatted = limit_value
                                cleaned = ""
                            else:
                                cleaned = formatted
                                status = "true_zero" if converted == 0 and raw_zero else "valid"
                            if formatted != working:
                                change_types.append("numeric_format")
                            if target_unit and (source_unit != target_unit or factor not in {"", "1"} or offset not in {"", "0"}):
                                change_types.append("unit_conversion")
                    except CleanError:
                        status = "invalid_unit"
                        error_code = "unknown_unit"
                    except (InvalidOperation, OverflowError) as exc:
                        status = "invalid_storage"
                        error_code = "precision_failure"
            if error_code == "invalid_numeric_storage":
                status = "invalid_storage"
                cleaned = ""
                limit_value = ""
        elif status is None:
            cleaned = working
            status = "valid_text"
            if field["type"] == "categorical":
                allowed = field["allowed_values"]
                candidates = [x for x in allowed if (x.casefold() == working.casefold() if field["casefold"] else x == working)]
                if not candidates:
                    status = "invalid_storage"
                    cleaned = ""
                    error_code = "invalid_category"
        raw_status = status
        if status not in {"valid", "valid_text", "true_zero"}:
            cleaned = ""
        if error_code:
            severity = "error"
            messages = {
                "invalid_numeric_storage": "value is not a finite number under declared separators",
                "declared_invalid_storage": "cell matches a declared invalid-storage token",
                "unknown_unit": f"unit {source_unit!r} has no declared conversion to {target_unit!r}",
                "non_integer_result": "converted value is not an integer",
                "invalid_category": "category is outside allowed_values",
                "precision_failure": "deterministic decimal formatting failed",
            }
            self.issue(severity, "field", record["source_row"], output_name, error_code, messages.get(error_code, error_code), raw, {"source_unit": source_unit, "target_unit": target_unit}, "raw retained; no imputation; cleaned value left empty")
        if field["required"] and status == "missing":
            self.issue("error", "field", record["source_row"], output_name, "required_missing", "required field is missing", raw, resolution="left missing; not imputed")
        elif status == "missing":
            self.issue("info", "field", record["source_row"], output_name, "missing_value", "declared missing token", raw, resolution="left missing; not imputed")
        elif status in {"not_detected", "below_limit", "above_limit", "not_applicable"}:
            self.issue("info", "field", record["source_row"], output_name, "classified_" + status, f"stored as {status}; qualifier/limit preserved separately", raw, resolution="no numeric substitution")
        if numeric is not None and status in {"valid", "true_zero"}:
            check_value = Decimal(cleaned)
            if "min" in field and check_value < Decimal(field["min"]):
                self.issue(field["out_of_range_severity"], "field", record["source_row"], output_name, "below_qc_range", f"cleaned value below declared minimum {field['min']}", raw, {"cleaned_value": cleaned}, "value retained and flagged")
            if "max" in field and check_value > Decimal(field["max"]):
                self.issue(field["out_of_range_severity"], "field", record["source_row"], output_name, "above_qc_range", f"cleaned value above declared maximum {field['max']}", raw, {"cleaned_value": cleaned}, "value retained and flagged")
        if status not in {"valid", "valid_text"}:
            change_types.append("classify_" + status)
        if change_types or cleaned != raw:
            self.change(record, output_name, ";".join(dict.fromkeys(change_types + (["value_change"] if cleaned != raw and not change_types else []))), raw, cleaned, f"fields.{output_name}", "raw preserved in raw_values.csv; no imputation", source_unit, target_unit)
        observation = {"source_row": record["source_row"], "source_line": record["source_line"], "field": output_name, "source_field": field["source"], "raw_value": raw, "raw_status": raw_status, "cleaned_value": cleaned, "cleaned_status": status, "qualifier": qualifier, "limit_value": limit_value, "source_unit": source_unit, "target_unit": target_unit, "conversion_factor": factor, "conversion_offset": offset, "retained": "true", "duplicate_group_id": ""}
        record["clean"][output_name] = cleaned
        record["clean"][output_name + "__qc_status"] = status
        record["clean"][output_name + "__qualifier"] = qualifier
        record["clean"][output_name + "__limit_value"] = limit_value
        record["obs"][output_name] = observation
        self.observations.append(observation)

    def process(self) -> None:
        for record in self.records:
            record["clean"] = {"__source_row": str(record["source_row"])}
            record["obs"] = {}
            record["retained"] = True
            for output_name in self.fields:
                self.process_field(record, output_name)
            for extra in self.extras:
                record["clean"][extra] = record["raw"].get(extra, "")
        self.find_duplicates()
        for record in self.records:
            for observation in record["obs"].values():
                observation["retained"] = "true" if record["retained"] else "false"

    def evidence(self, group: list[dict]) -> tuple[list[str], dict]:
        names = [name for name in group[0]["clean"] if name != "__source_row"]
        conflicts = []
        evidence = {}
        for name in names:
            cleaned_values = [record["clean"].get(name, "") for record in group]
            source = self.fields[name]["source"] if name in self.fields else name
            raw_values = [record["raw"].get(source, "") for record in group]
            if len(set(cleaned_values)) > 1:
                conflicts.append(name)
            if len(set(cleaned_values)) > 1 or len(set(raw_values)) > 1:
                evidence[name] = [{"source_row": record["source_row"], "raw_value": raw, "cleaned_value": clean} for record, raw, clean in zip(group, raw_values, cleaned_values)]
        return conflicts, evidence

    def near_equivalent(self, left: dict, right: dict) -> bool:
        near = self.rules["duplicates"]["near"]
        for name in near["compare_fields"]:
            a = left["obs"][name]
            b = right["obs"][name]
            nonvalue_a = a["cleaned_status"] in NONVALUE
            nonvalue_b = b["cleaned_status"] in NONVALUE
            if nonvalue_a or nonvalue_b:
                if not near["match_missing"] or a["cleaned_status"] != b["cleaned_status"]:
                    return False
                continue
            if self.fields[name]["type"] in {"decimal", "integer"}:
                tolerance = Decimal(near["numeric_tolerances"].get(name, "0"))
                if abs(Decimal(a["cleaned_value"]) - Decimal(b["cleaned_value"])) > tolerance:
                    return False
            else:
                av = a["cleaned_value"]
                bv = b["cleaned_value"]
                if near["text_casefold"]:
                    av, bv = av.casefold(), bv.casefold()
                if av != bv:
                    return False
        return True

    def find_duplicates(self) -> None:
        key_fields = self.rules["keys"]["primary"]
        if key_fields:
            groups = OrderedDict()
            for record in self.records:
                values = [record["clean"].get(name, "") for name in key_fields]
                if any(value == "" for value in values):
                    self.issue("error", "row", record["source_row"], ";".join(key_fields), "missing_primary_key", "blank primary key component; row excluded from exact-key grouping", evidence={"values": values}, resolution="row retained")
                    continue
                groups.setdefault(tuple(values), []).append(record)
            for key, group in groups.items():
                if len(group) < 2:
                    continue
                group_id = f"D{len(self.duplicate_rows) + 1:05d}"
                conflicts, evidence = self.evidence(group)
                members = [record["source_row"] for record in group]
                dropped = []
                retained = list(members)
                retention = self.rules["duplicates"]["retention"]
                if conflicts:
                    self.issue("error", "row", ";".join(map(str, members)), ";".join(key_fields), "primary_key_conflict", "same declared primary key has conflicting cleaned fields", evidence={"conflict_fields": conflicts, "values": evidence}, resolution="all conflicting rows retained; inspect duplicates.csv")
                elif retention in {"first", "last"}:
                    keeper = group[0] if retention == "first" else group[-1]
                    dropped = [record["source_row"] for record in group if record is not keeper]
                    retained = [keeper["source_row"]]
                    for record in group:
                        if record is not keeper:
                            record["retained"] = False
                            self.change(record, "*", "duplicate_remove", json.dumps(record["raw"], ensure_ascii=False, sort_keys=True), "", f"duplicates.retention={retention}", f"removed conflict-free exact-key duplicate; retained source_row {keeper['source_row']}; evidence {group_id}")
                    self.issue("warning", "row", ";".join(map(str, members)), ";".join(key_fields), "exact_duplicate_collapsed", f"conflict-free duplicate group collapsed by retention={retention}", evidence={"dropped": dropped, "retained": retained}, resolution="raw rows and observations retained with retained=false")
                else:
                    self.issue("warning", "row", ";".join(map(str, members)), ";".join(key_fields), "exact_duplicate_retained", "duplicate key found; retention=keep_all", evidence={"conflict_fields": conflicts}, resolution="all rows retained")
                for record in group:
                    for observation in record["obs"].values():
                        observation["duplicate_group_id"] = group_id
                self.duplicate_rows.append({"duplicate_group_id": group_id, "kind": "primary_exact", "key_json": json.dumps(dict(zip(key_fields, key)), ensure_ascii=False, sort_keys=True), "member_source_rows": json.dumps(members), "retained_source_rows": json.dumps(retained), "dropped_source_rows": json.dumps(dropped), "conflict_fields": json.dumps(conflicts), "evidence_json": json.dumps(evidence, ensure_ascii=False, sort_keys=True)})
        near = self.rules["duplicates"]["near"]
        if near["keys"]:
            groups = OrderedDict()
            for record in self.records:
                key = tuple(record["clean"].get(name, "") for name in near["keys"])
                groups.setdefault(key, []).append(record)
            for key, group in groups.items():
                if any(value == "" for value in key):
                    continue  # Blank near-keys are unknown, not evidence of similarity.
                for index, left in enumerate(group):
                    for right in group[index + 1:]:
                        if not self.near_equivalent(left, right):
                            continue
                        group_id = f"D{len(self.duplicate_rows) + 1:05d}"
                        pair = [left, right]
                        conflicts, evidence = self.evidence(pair)
                        members = [left["source_row"], right["source_row"]]
                        for record in pair:
                            for observation in record["obs"].values():
                                observation["duplicate_group_id"] = ";".join(filter(None, [observation["duplicate_group_id"], group_id]))
                        self.issue("warning", "row", ";".join(map(str, members)), ";".join(near["keys"]), "near_duplicate", "declared near-key and comparison tolerances matched", evidence={"conflict_fields": conflicts, "values": evidence}, resolution="both rows retained; near duplicates are never auto-collapsed")
                        self.duplicate_rows.append({"duplicate_group_id": group_id, "kind": "near", "key_json": json.dumps(dict(zip(near["keys"], key)), ensure_ascii=False, sort_keys=True), "member_source_rows": json.dumps(members), "retained_source_rows": json.dumps(members), "dropped_source_rows": "[]", "conflict_fields": json.dumps(conflicts), "evidence_json": json.dumps(evidence, ensure_ascii=False, sort_keys=True)})

    def export(self, output_dir: Path) -> None:
        cleaned_fields = ["__source_row"] + [item for name in self.fields for item in (name, name + "__qc_status", name + "__qualifier", name + "__limit_value")] + self.extras
        retained_records = [record for record in self.records if record["retained"]]
        write_csv(output_dir / "cleaned.csv", cleaned_fields, [record["clean"] for record in retained_records])
        write_csv(output_dir / "raw_values.csv", ["source_row", "source_line", "field", "raw_value"], self.raw_rows)
        obs_fields = ["source_row", "source_line", "field", "source_field", "raw_value", "raw_status", "cleaned_value", "cleaned_status", "qualifier", "limit_value", "source_unit", "target_unit", "conversion_factor", "conversion_offset", "retained", "duplicate_group_id"]
        write_csv(output_dir / "observations.csv", obs_fields, self.observations)
        change_fields = ["change_id", "source_row", "source_line", "field", "change_type", "raw_value", "cleaned_value", "unit_from", "unit_to", "rule", "detail"]
        changes = []
        for index, change in enumerate(self.changes, 1):
            changes.append({"change_id": f"C{index:06d}", **change})
        write_csv(output_dir / "change_log.csv", change_fields, changes)
        duplicate_fields = ["duplicate_group_id", "kind", "key_json", "member_source_rows", "retained_source_rows", "dropped_source_rows", "conflict_fields", "evidence_json"]
        write_csv(output_dir / "duplicates.csv", duplicate_fields, self.duplicate_rows)
        # Add empty/all-missing findings after actual cleaned rows are known.
        if not retained_records:
            self.issue("warning", "dataset", "", "", "empty_cleaned_table", "cleaned table has a header but zero data rows", resolution="no statistics inferred")
        for name in self.fields:
            statuses = [record["clean"][name + "__qc_status"] for record in retained_records]
            if statuses and all(status == "missing" for status in statuses):
                self.issue("warning", "field", "", name, "all_missing_column", "every retained value is missing", resolution="column retained; no imputation")
            elif statuses and all(status in NONVALUE for status in statuses):
                self.issue("warning", "field", "", name, "all_nonvalue_column", "no retained valid numeric/text value", resolution="column retained; statuses preserved")
        issue_fields = ["issue_id", "severity", "scope", "source_row", "field", "code", "message", "raw_value", "evidence_json", "resolution"]
        issues = []
        for index, issue in enumerate(self.issues, 1):
            issues.append({"issue_id": f"I{index:06d}", **issue, "evidence_json": json.dumps(issue.pop("evidence"), ensure_ascii=False, sort_keys=True)})
        write_csv(output_dir / "issues.csv", issue_fields, issues)


def read_csv_dicts(path: Path) -> list[dict]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def compute_quality(output_dir: Path, input_rows: int) -> dict:
    """Recompute descriptive QC counts from actual exported files, never source expectations."""
    cleaned = read_csv_dicts(output_dir / "cleaned.csv")
    observations = read_csv_dicts(output_dir / "observations.csv")
    changes = read_csv_dicts(output_dir / "change_log.csv")
    issues = read_csv_dicts(output_dir / "issues.csv")
    duplicates = read_csv_dicts(output_dir / "duplicates.csv")
    raw_values = read_csv_dicts(output_dir / "raw_values.csv")
    fields = sorted({row["field"] for row in observations})
    # Derive QC status metrics from the wide cleaned CSV itself. Observations
    # supply the declared field list; the validator independently cross-checks both.
    retained = [
        {"field": name, "cleaned_status": row.get(name + "__qc_status") or ""}
        for row in cleaned for name in fields
    ]
    status_counts = Counter(row["cleaned_status"] for row in retained)
    field_metrics = {}
    for name in fields:
        rows = [row for row in retained if row["field"] == name]
        counts = Counter(row["cleaned_status"] for row in rows)
        field_metrics[name] = {
            "rows": len(rows),
            "status_counts": dict(sorted(counts.items())),
            "all_missing": bool(rows) and all(row["cleaned_status"] == "missing" for row in rows),
            "all_nonvalue": bool(rows) and all(row["cleaned_status"] in NONVALUE for row in rows),
        }
    change_types = Counter(kind for row in changes for kind in row["change_type"].split(";") if kind)
    issue_codes = Counter(row["code"] for row in issues)
    severity = Counter(row["severity"] for row in issues)
    duplicate_kinds = Counter(row["kind"] for row in duplicates)
    return {
        "schema_version": SCHEMA_VERSION,
        "basis": "counts recomputed from actual cleaned.csv and exported logs; no population inference",
        "input_rows": input_rows,
        "output_rows": len(cleaned),
        "removed_duplicate_rows": input_rows - len(cleaned),
        "raw_value_cells": len(raw_values),
        "retained_observations": len(retained),
        "status_counts": {status: status_counts.get(status, 0) for status in STATUSES},
        "other_status_counts": {key: value for key, value in sorted(status_counts.items()) if key not in STATUSES},
        "field_metrics": field_metrics,
        "change_count": len(changes),
        "change_type_counts": dict(sorted(change_types.items())),
        "issue_count": len(issues),
        "issue_severity_counts": dict(sorted(severity.items())),
        "issue_code_counts": dict(sorted(issue_codes.items())),
        "duplicate_group_count": len(duplicates),
        "duplicate_kind_counts": dict(sorted(duplicate_kinds.items())),
        "cleaned_sha256": sha256_file(output_dir / "cleaned.csv"),
    }


def result_baseline(case_id: str) -> dict:
    return {"case_id": case_id, "status": "in_progress", "summary": {}, "sources": [], "artifacts": {}, "errors": [], "warnings": [], "uncertainty": [], "reproducibility": {}}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Clean a CSV using explicit versioned JSON rules; never impute source values.")
    parser.add_argument("--input", required=True, type=Path, help="read-only source CSV")
    parser.add_argument("--rules", required=True, type=Path, help="UTF-8 cleaning rules JSON")
    parser.add_argument("--output-dir", required=True, type=Path, help="directory for generated artifacts")
    parser.add_argument("--case-id", required=True, help="case identifier copied verbatim to result.json")
    parser.add_argument("--fail-on-error", action="store_true", help="return 5 after exports if any error-severity QC issue exists")
    args = parser.parse_args(argv)
    result = result_baseline(args.case_id)
    result_collision = False
    try:
        # Resolve all generated targets and both read-only inputs before the first
        # directory/artifact write. Source/rules named result.json or manifest.json
        # are collisions too, and are never replaced by an early failure result.
        input_candidate = args.input.resolve(strict=False)
        rules_candidate = args.rules.resolve(strict=False)
        output_resolved = args.output_dir.resolve(strict=False)
        generated_paths = {name: (output_resolved / name).resolve(strict=False) for name in CORE_FILES + ("manifest.json", "result.json")}
        collisions = sorted(
            f"{role}={path} collides with generated {name}"
            for name, target in generated_paths.items()
            for role, path in (("input", input_candidate), ("rules", rules_candidate))
            if target == path
        )
        result_collision = generated_paths["result.json"] in {input_candidate, rules_candidate}
        require(not collisions, "refusing to overwrite an input or rules file: " + "; ".join(collisions))
        input_path = args.input.resolve(strict=True)
        rules_path = args.rules.resolve(strict=True)
        args.output_dir.mkdir(parents=True, exist_ok=True)
        if not args.output_dir.is_dir():
            raise CleanError("--output-dir is not a directory")
        write_json(args.output_dir / "result.json", result)
        input_hash = sha256_file(input_path)
        rules_hash = sha256_file(rules_path)
        result["sources"] = [{"role": "input_csv", "path": str(input_path), "sha256": input_hash}, {"role": "rules_json", "path": str(rules_path), "sha256": rules_hash}]
        result["reproducibility"] = {"input_sha256": input_hash, "rules_sha256": rules_hash, "script_sha256": sha256_file(Path(__file__).resolve()), "python_version": platform.python_version()}
        write_json(args.output_dir / "result.json", result)
        rules = validate_rules(read_json_strict(rules_path))
        text, encoding = decode_input(input_path, rules["input"])
        dataset_issues = []
        if rules["input"]["encoding"] == "auto":
            dataset_issues.append({"severity": "info", "scope": "dataset", "source_row": "", "field": "", "code": "encoding_selected", "message": f"first strict auto candidate that decoded: {encoding}", "raw_value": "", "evidence": {}, "resolution": "verify mojibake manually; successful decoding does not prove semantic encoding correctness"})
        header, records, delimiter = parse_csv(text, rules["input"], dataset_issues)
        missing_sources = [field["source"] for field in rules["fields"].values() if field["source"] not in header]
        require(not missing_sources, f"mapped source columns absent from CSV: {missing_sources}")
        missing_unit_fields = [field["unit_field"] for field in rules["fields"].values() if field.get("unit_field") and field["unit_field"] not in header]
        require(not missing_unit_fields, f"unit columns absent from CSV: {missing_unit_fields}")
        run = Run(rules, header, records, dataset_issues)
        run.process()
        run.export(args.output_dir)
        quality = compute_quality(args.output_dir, len(records))
        write_json(args.output_dir / "quality_report.json", quality)
        artifact_hashes = {name: sha256_file(args.output_dir / name) for name in CORE_FILES}
        errors = [row for row in read_csv_dicts(args.output_dir / "issues.csv") if row["severity"] == "error"]
        warnings = [row for row in read_csv_dicts(args.output_dir / "issues.csv") if row["severity"] == "warning"]
        status = "completed_with_errors" if errors else ("completed_with_warnings" if warnings else "completed")
        manifest = {
            "schema_version": SCHEMA_VERSION, "case_id": args.case_id, "status": status,
            "input": {"path": str(input_path), "sha256": input_hash, "encoding": encoding, "delimiter": delimiter},
            "rules": {"path": str(rules_path), "sha256": rules_hash},
            "software": {"script": "scripts/clean_csv.py", "script_sha256": sha256_file(Path(__file__).resolve()), "python_version": platform.python_version()},
            "reproduce_command": ["python3", "scripts/clean_csv.py", "--input", "<input.csv>", "--rules", "<rules.json>", "--output-dir", "<output-dir>", "--case-id", args.case_id],
            "workorder": rules["workorder"], "aggregate_transcription": rules["aggregate_transcription"],
            "artifacts": artifact_hashes,
        }
        write_json(args.output_dir / "manifest.json", manifest)
        result.update({
            "status": status,
            "summary": {"input_rows": len(records), "output_rows": quality["output_rows"], "issue_count": quality["issue_count"], "error_count": len(errors), "warning_count": len(warnings), "change_count": quality["change_count"]},
            "artifacts": {name.replace(".", "_"): name for name in CORE_FILES + ("manifest.json",)},
            "errors": [{"issue_id": row["issue_id"], "code": row["code"], "source_row": row["source_row"], "field": row["field"], "message": row["message"]} for row in errors],
            "warnings": [{"issue_id": row["issue_id"], "code": row["code"], "source_row": row["source_row"], "field": row["field"], "message": row["message"]} for row in warnings],
            "uncertainty": ["Successful character decoding does not prove the source encoding was semantically correct.", "Duplicate and QC flags require domain review; near duplicates are never automatically collapsed."] + (["Input is declared as an aggregate-table transcription; no population statistics or experimental uncertainty are inferred."] if rules["aggregate_transcription"] else []),
        })
        result["reproducibility"]["manifest"] = "manifest.json"
        result["reproducibility"]["output_sha256"] = {**artifact_hashes, "manifest.json": sha256_file(args.output_dir / "manifest.json")}
        write_json(args.output_dir / "result.json", result)
        print(json.dumps({"status": status, "output_dir": str(args.output_dir), "input_rows": len(records), "output_rows": quality["output_rows"], "errors": len(errors), "warnings": len(warnings)}, ensure_ascii=False))
        return 5 if args.fail_on_error and errors else 0
    except (CleanError, OSError, UnicodeError, csv.Error) as exc:
        result["status"] = "failed"
        result["errors"] = [{"code": "execution_or_input_failure", "message": str(exc)}]
        result["uncertainty"] = ["Run failed; absent outputs must not be interpreted as clean or empty data."]
        try:
            if not result_collision:
                args.output_dir.mkdir(parents=True, exist_ok=True)
                write_json(args.output_dir / "result.json", result)
        except Exception:
            pass
        print(f"ERROR [case_id={args.case_id!r}]: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        result["status"] = "failed"
        result["errors"] = [{"code": "unexpected_processing_failure", "message": f"{type(exc).__name__}: {exc}"}]
        try:
            if not result_collision:
                args.output_dir.mkdir(parents=True, exist_ok=True)
                write_json(args.output_dir / "result.json", result)
        except Exception:
            pass
        print(f"ERROR [case_id={args.case_id!r}]: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
