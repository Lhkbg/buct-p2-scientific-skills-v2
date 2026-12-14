#!/usr/bin/env python3
"""Network-free Harbor task wrapper for scientific-artwork-preflight.

Public task CLI:
  run_task.py <case.json> <task.md> <resources.yaml> <output_directory>
              [--work-directory /app/work] [--budget-seconds 900]

The three-argument export_artwork.py helper remains unchanged. This wrapper
reads the actual dynamic output_contract, writes an early partial result, runs
the helper, revalidates the real final artifact, and validates result fields
and portable references. Unknown contract fields stay null and fail required-
field validation; the wrapper never fills them with invented values.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from typing import Any


def dump(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def relative_output_path(raw: Any, label: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{label} must be a nonempty relative path")
    value = raw.replace("\\", "/")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or value.startswith("/"):
        raise ValueError(f"{label} must be portable and remain below the output directory")
    return path.as_posix()


def resolve_output(root: Path, relative: str) -> Path:
    target = (root / relative).resolve()
    target.relative_to(root.resolve())
    return target


def normalize_contract(raw: Any) -> list[dict[str, Any]]:
    """Adapt common field-list, mapping, and JSON-Schema-like contracts."""
    if not isinstance(raw, dict):
        raise ValueError("output_contract must be an object")
    container = raw.get("fields", raw.get("required_fields", raw.get("properties")))
    required_names = set(raw.get("required", [])) if isinstance(raw.get("required"), list) else set()
    fields: list[dict[str, Any]] = []
    if isinstance(container, list):
        for item in container:
            if isinstance(item, str):
                fields.append({"name": item, "required": True})
            elif isinstance(item, dict) and isinstance(item.get("name"), str):
                spec = copy.deepcopy(item)
                spec.setdefault("required", True)
                fields.append(spec)
            else:
                raise ValueError("each output_contract field needs a string name")
    elif isinstance(container, dict):
        for name, item in container.items():
            spec = copy.deepcopy(item) if isinstance(item, dict) else {"type": item}
            spec["name"] = name
            spec.setdefault("required", name in required_names or container is raw.get("required_fields"))
            fields.append(spec)
    else:
        # A bare field mapping is also accepted, but reserved container keys are
        # not silently reinterpreted as requested result fields.
        reserved = {"artifacts", "required", "description", "version"}
        for name, item in raw.items():
            if name in reserved:
                continue
            spec = copy.deepcopy(item) if isinstance(item, dict) else {"type": item}
            spec["name"] = name
            spec.setdefault("required", True)
            fields.append(spec)
    if not fields or len({field["name"] for field in fields}) != len(fields):
        raise ValueError("output_contract must contain uniquely named fields")
    artifacts = raw.get("artifacts", {})
    if isinstance(artifacts, dict):
        for field in fields:
            role = str(field.get("role", field.get("source", "")))
            for key in (field["name"], role):
                item = artifacts.get(key)
                if isinstance(item, str):
                    field.setdefault("path", item)
                elif isinstance(item, dict):
                    for key2 in ("path", "file_name", "output_path", "relative_path"):
                        if key2 in item:
                            field.setdefault("path", item[key2])
    return fields


def field_role(field: dict[str, Any]) -> str:
    explicit = field.get("role", field.get("source"))
    if isinstance(explicit, str) and explicit:
        return explicit.strip().lower().replace("-", "_")
    name = "".join(character for character in field["name"].lower() if character.isalnum())
    aliases = {
        "caseid": "case_id", "status": "status", "executionstatus": "status",
        "artifact": "artifact", "artwork": "artifact", "figure": "artifact",
        "figurepath": "artifact", "outputartifact": "artifact", "primaryartifact": "artifact",
        "preflight": "preflight", "preflightpath": "preflight", "preflightreport": "preflight",
        "preview": "preview", "previewpath": "preview",
        "checks": "checks", "measurements": "checks", "preflightchecks": "checks",
        "allpass": "all_pass", "preflightpass": "all_pass", "technicalpass": "all_pass",
        "requirements": "requirements", "normalizedrequirements": "requirements",
        "errors": "errors", "errorrecords": "errors", "changes": "changes",
        "uncertainty": "uncertainty", "limitations": "uncertainty", "unknownchecks": "unknown_checks",
        "sources": "sources", "sourceids": "sources", "provenance": "sources",
        "artifacts": "artifacts", "artifactreferences": "artifacts",
        "contractvalidation": "contract_validation",
    }
    return aliases.get(name, "unknown")


def field_path(fields: list[dict[str, Any]], role: str) -> str | None:
    for field in fields:
        if field_role(field) != role:
            continue
        for key in ("path", "output_path", "relative_path", "file_name"):
            if key in field:
                return relative_output_path(field[key], f"{field['name']}.{key}")
    return None


def initial_value(role: str, case_id: Any) -> Any:
    if role == "case_id":
        return case_id
    if role == "status":
        return "partial"
    if role in ("errors", "changes", "uncertainty", "unknown_checks", "sources"):
        return []
    return None


def input_value(case: dict[str, Any], names: tuple[str, ...]) -> Any:
    containers = [case]
    for key in ("inputs", "artwork", "figure", "task_inputs"):
        if isinstance(case.get(key), dict):
            containers.append(case[key])
    for container in containers:
        for name in names:
            if name in container:
                return container[name]
    artifacts = case.get("artifacts", case.get("input_artifacts"))
    if isinstance(artifacts, list):
        for item in artifacts:
            if isinstance(item, dict) and str(item.get("role", item.get("kind", ""))) in names:
                return item.get("path", item.get("file"))
    return None


def resolve_input(raw: Any, case_path: Path) -> Path | None:
    if not isinstance(raw, str) or not raw:
        return None
    path = Path(raw)
    return path.resolve() if path.is_absolute() else (case_path.parent / path).resolve()


def contract_type_matches(value: Any, expected: Any) -> bool:
    if expected in (None, "", "any", "null") or value is None:
        return True
    types = expected if isinstance(expected, list) else [expected]
    for item in types:
        name = str(item).lower()
        if name in ("string", "str", "path", "uri") and isinstance(value, str):
            return True
        if name in ("object", "dict", "json") and isinstance(value, dict):
            return True
        if name in ("array", "list") and isinstance(value, list):
            return True
        if name in ("boolean", "bool") and isinstance(value, bool):
            return True
        if name in ("number", "integer", "float") and isinstance(value, (int, float)) and not isinstance(value, bool):
            return True
    return False


def validate_contract(result: dict[str, Any], fields: list[dict[str, Any]], output: Path) -> dict[str, Any]:
    errors: list[dict[str, Any]] = []
    references: dict[str, Any] = {}
    for field in fields:
        name, role = field["name"], field_role(field)
        value = result.get(name)
        if role == "contract_validation":
            # This field receives the validation of all other fields; requiring
            # it to be prefilled would make validation circular.
            continue
        if field.get("required", False) and value is None:
            errors.append({"field": name, "error": "required field is null or unsupported by the adapter"})
        if value is not None and not contract_type_matches(value, field.get("type")):
            errors.append({"field": name, "error": f"value does not match declared type {field.get('type')!r}"})
        if role in ("artifact", "preflight", "preview") and isinstance(value, (str, dict)):
            reference_value = value.get("path") if isinstance(value, dict) else value
            if not isinstance(reference_value, str):
                errors.append({"field": name, "error": "artifact reference object needs a path string"})
                continue
            try:
                relative = relative_output_path(reference_value, name)
                target = resolve_output(output, relative)
                exists = target.is_file()
                references[name] = {"path": relative, "exists": exists, "sha256": sha256(target) if exists else None}
                if not exists:
                    errors.append({"field": name, "error": "artifact reference does not resolve to an actual file"})
            except (ValueError, OSError) as exc:
                errors.append({"field": name, "error": str(exc)})
    missing = [field["name"] for field in fields if field["name"] not in result]
    for name in missing:
        errors.append({"field": name, "error": "dynamic contract field omitted"})
    return {"all_pass": not errors, "checked_field_count": len(fields), "errors": errors, "references": references}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run scientific artwork export/preflight as a Harbor task.")
    parser.add_argument("case_json")
    parser.add_argument("task_md")
    parser.add_argument("resources_yaml")
    parser.add_argument("output_directory")
    parser.add_argument("--work-directory", default="/app/work")
    parser.add_argument("--budget-seconds", type=float, default=900.0, help="Total task budget; tiny values are supported for deadline tests.")
    args = parser.parse_args(argv)
    started = time.monotonic()
    if not (isinstance(args.budget_seconds, (int, float)) and args.budget_seconds > 0):
        parser.error("--budget-seconds must be positive")
    reserve = min(20.0, max(0.05, args.budget_seconds * 0.06))
    output = Path(args.output_directory).resolve()
    work = Path(args.work_directory).resolve()
    output.mkdir(parents=True, exist_ok=True)
    result_path = output / "result.json"
    case_path = Path(args.case_json).resolve()
    case_id: Any = None
    case: dict[str, Any] = {}
    fields: list[dict[str, Any]] = []
    result: dict[str, Any] = {"case_id": None, "status": "failed", "errors": []}
    errors: list[dict[str, Any]] = []
    uncertainty: list[str] = []
    changes: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []
    final_report: dict[str, Any] | None = None
    references: dict[str, str] = {}
    export_report_path: Path | None = None

    def write_result(status: str) -> None:
        result["case_id"] = case_id
        result["status"] = status
        # Always expose these actual run records, including when the dynamic
        # contract uses different names for them.
        result["errors"] = errors
        result["uncertainty"] = uncertainty
        result["changes"] = changes
        result["sources"] = sources
        if references:
            result["artifacts"] = references
        for field in fields:
            name, role = field["name"], field_role(field)
            dynamic_values = {
                "case_id": case_id, "status": status, "errors": errors,
                "uncertainty": uncertainty, "changes": changes,
                "sources": sources, "artifacts": references,
                "unknown_checks": (final_report or {}).get("unknown_checks", []),
            }
            if role in dynamic_values:
                result[name] = dynamic_values[role]
            elif role != "contract_validation":
                result.setdefault(name, initial_value(role, case_id))
        dump(result_path, result)
        if fields:
            validation = validate_contract(result, fields, output)
            dump(output / "contract_validation.json", validation)
            for field in fields:
                if field_role(field) == "contract_validation":
                    result[field["name"]] = validation
            dump(result_path, result)

    try:
        try:
            loaded = read_json(case_path)
            if not isinstance(loaded, dict):
                raise ValueError("case.json must contain an object")
            case = loaded
            case_id = case.get("case_id")
            if case_id is None:
                raise ValueError("case.json is missing exact case_id")
            sources.append({"role": "case", "name": case_path.name, "sha256": sha256(case_path)})
        except Exception as exc:
            errors.append({"category": "missing_input", "stage": "case_intake", "message": str(exc)})
            write_result("failed")
            return 1

        # A minimal honest record exists before task/resources/schema adaptation
        # or figure execution can fail. The exact known case_id is retained.
        write_result("partial")
        try:
            raw_contract = case.get("output_contract")
            if raw_contract is None and isinstance(case.get("task"), dict):
                raw_contract = case["task"].get("output_contract")
            fields = normalize_contract(raw_contract)
            for field in fields:
                result[field["name"]] = initial_value(field_role(field), case_id)
            write_result("partial")
            if work == output or output in work.parents:
                raise RuntimeError("work directory must be separate from and not inside output directory")
            work.mkdir(parents=True, exist_ok=True)
            task_path = Path(args.task_md).resolve()
            resources_path = Path(args.resources_yaml).resolve()
            task_text = task_path.read_text(encoding="utf-8")
            resources_text = resources_path.read_text(encoding="utf-8")
            if not task_text.strip():
                raise ValueError("task.md is empty")
            if not resources_text.strip():
                raise ValueError("resources.yaml is empty")
            sources.extend([
                {"role": "task", "name": task_path.name, "sha256": sha256(task_path)},
                {"role": "resources", "name": resources_path.name, "sha256": sha256(resources_path)},
            ])
        except RuntimeError:
            raise
        except Exception as exc:
            errors.append({"category": "missing_input", "stage": "task_resources_or_contract", "message": str(exc)})
            write_result("failed")
            return 1

        artifact_rel = field_path(fields, "artifact")
        preflight_rel = field_path(fields, "preflight") or "preflight.json"
        preview_rel = field_path(fields, "preview") or "preview.png"
        req_raw = input_value(case, ("requirements", "artwork_requirements", "requirements_json"))
        figure_raw = input_value(case, ("figure_script", "figure_source", "source_script"))
        figure_script = resolve_input(figure_raw, case_path)
        requirements_input = resolve_input(req_raw, case_path) if isinstance(req_raw, str) else None
        if isinstance(req_raw, dict):
            requirements_path = work / "case-requirements.json"
            dump(requirements_path, req_raw)
        elif requirements_input is not None:
            requirements_path = requirements_input
        else:
            errors.append({"category": "missing_input", "stage": "requirements_discovery", "message": "no requirements object or requirements_json path was supplied"})
            write_result("failed")
            return 1
        if figure_script is None or not figure_script.is_file():
            errors.append({"category": "missing_input", "stage": "figure_source_discovery", "message": "make_figure source script is missing"})
            write_result("failed")
            return 1
        if not requirements_path.is_file():
            errors.append({"category": "missing_input", "stage": "requirements_discovery", "message": "requirements JSON does not exist"})
            write_result("failed")
            return 1
        figure_hash = sha256(figure_script)
        sources.extend([
            {"role": "figure_script", "name": figure_script.name, "sha256": figure_hash},
            {"role": "requirements", "name": requirements_path.name, "sha256": sha256(requirements_path)},
        ])
        req_data = read_json(requirements_path)
        requested_name = req_data.get("file_name") if isinstance(req_data, dict) else None
        if not isinstance(requested_name, str):
            raise ValueError("requirements do not contain file_name")
        artifact_rel = artifact_rel or relative_output_path(requested_name, "requirements.file_name")
        if PurePosixPath(artifact_rel).name != requested_name:
            raise ValueError(f"contract artifact basename {PurePosixPath(artifact_rel).name!r} conflicts with requirements file_name {requested_name!r}")

        export_dir = Path(tempfile.mkdtemp(prefix="artwork-export-", dir=work))
        env = os.environ.copy()
        remaining = args.budget_seconds - (time.monotonic() - started)
        child_budget = max(0.01, remaining - reserve)
        env.update({"PYTHONDONTWRITEBYTECODE": "1", "ARTWORK_TOTAL_BUDGET_SECONDS": str(child_budget)})
        cli = Path(__file__).resolve().with_name("export_artwork.py")
        completed = subprocess.run(
            [sys.executable, "-B", str(cli), str(requirements_path), str(figure_script), str(export_dir)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=env, timeout=child_budget,
        )
        export_report_path = export_dir / "preflight.json"
        if not export_report_path.is_file():
            raise RuntimeError(f"helper emitted no preflight report (exit {completed.returncode}): {completed.stderr[-2000:]}")
        export_report = read_json(export_report_path)
        source_artifact = export_dir / requested_name
        if not source_artifact.is_file():
            category = "measurement_unknown" if export_report.get("unknown_checks") else "execution_failure"
            errors.append({"category": category, "stage": "figure_execution", "message": f"helper did not produce {requested_name}", "helper_exit": completed.returncode, "stderr": completed.stderr[-2000:]})
            final_report = export_report
            failure_preflight = resolve_output(output, preflight_rel)
            dump(failure_preflight, export_report)
            references["preflight"] = preflight_rel
            source_preview = export_dir / "preview.png"
            if source_preview.is_file():
                failure_preview = resolve_output(output, preview_rel)
                failure_preview.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source_preview, failure_preview)
                references["preview"] = preview_rel
            for field in fields:
                name, role = field["name"], field_role(field)
                if role in references:
                    result[name] = references[role]
                elif role == "checks":
                    result[name] = export_report.get("checks")
                elif role == "requirements":
                    result[name] = export_report.get("requirements")
                elif role == "all_pass":
                    result[name] = export_report.get("all_pass")
            write_result("failed" if category == "execution_failure" else "partial")
            return 1 if category == "execution_failure" else 2
        if sha256(figure_script) != figure_hash:
            raise RuntimeError("figure source changed during execution")

        final_artifact = resolve_output(output, artifact_rel)
        final_preflight = resolve_output(output, preflight_rel)
        final_preview = resolve_output(output, preview_rel)
        final_artifact.parent.mkdir(parents=True, exist_ok=True)
        final_preflight.parent.mkdir(parents=True, exist_ok=True)
        final_preview.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_artifact, final_artifact)
        if sha256(final_artifact) != sha256(source_artifact):
            raise RuntimeError("final artifact hash differs after copying")
        changes.append({"operation": "copy_export_to_final", "path": artifact_rel, "sha256": sha256(final_artifact)})

        # Reopen and remeasure the actual renamed/copied final artifact and
        # render its final preview. Identical hashes allow only the prior RGB
        # color-conversion comparison to be carried forward, never a new value.
        module_spec = importlib.util.spec_from_file_location("artwork_revalidator", cli)
        if module_spec is None or module_spec.loader is None:
            raise RuntimeError("cannot load final revalidator")
        module = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(module)
        if module.DEPENDENCY_ERROR:
            raise RuntimeError(module.DEPENDENCY_ERROR)
        remaining = args.budget_seconds - (time.monotonic() - started)
        module.GLOBAL_DEADLINE = module.GlobalDeadline(max(0.01, remaining))
        final_report = module.make_preflight(
            final_artifact, final_preview, export_report["requirements"], export_report.get("execution", {}),
            export_report.get("conversion"), work / "source-rgb-unavailable-after-copy.png", prior_report=export_report,
        )
        dump(final_preflight, final_report)
        references = {"artifact": artifact_rel, "preflight": preflight_rel, "preview": preview_rel}

        for field in fields:
            name, role = field["name"], field_role(field)
            representation = field.get("representation", "value" if role in ("checks", "requirements") else "reference")
            if role in ("artifact", "preflight", "preview"):
                value: Any = references[role]
                if isinstance(field.get("type"), str) and field["type"] in ("object", "dict") and representation == "reference":
                    target = resolve_output(output, value)
                    value = {"path": value, "sha256": sha256(target), "bytes": target.stat().st_size}
                result[name] = value
            elif role == "checks":
                result[name] = final_report.get("checks")
            elif role == "requirements":
                result[name] = final_report.get("requirements")
            elif role == "all_pass":
                result[name] = final_report.get("all_pass")
            elif role == "unknown_checks":
                result[name] = final_report.get("unknown_checks", [])
            elif role == "contract_validation":
                result[name] = None  # populated after validation below
            elif role == "unknown":
                result[name] = None
        unknown = final_report.get("unknown_checks", [])
        if unknown:
            errors.append({"category": "measurement_unknown", "stage": "final_preflight", "checks": unknown})
            uncertainty.append("Requested measurements remained unknown: " + ", ".join(unknown))
        uncertainty.append("Human visual and scientific-content review remain external to automated preflight.")
        if completed.returncode not in (0, 2):
            errors.append({"category": "execution_failure", "stage": "helper", "message": completed.stderr[-2000:], "helper_exit": completed.returncode})
        write_result("partial")
        validation = validate_contract(result, fields, output)
        if any(field_role(field) == "contract_validation" for field in fields):
            for field in fields:
                if field_role(field) == "contract_validation":
                    result[field["name"]] = validation
        dump(output / "contract_validation.json", validation)
        write_result("success" if final_report.get("all_pass") is True and validation["all_pass"] and completed.returncode == 0 else "partial")
        return 0 if result["status"] == "success" else 2
    except subprocess.TimeoutExpired as exc:
        errors.append({"category": "execution_failure", "stage": "global_deadline", "message": f"task child exceeded shared budget: {exc}"})
        write_result("failed")
        return 1
    except Exception as exc:
        category = "missing_input" if isinstance(exc, (FileNotFoundError, json.JSONDecodeError, ValueError)) and not final_report else "execution_failure"
        errors.append({"category": category, "stage": "task_wrapper", "message": str(exc)})
        if os.environ.get("ARTWORK_TASK_DEBUG"):
            traceback.print_exc()
        write_result("failed")
        return 1
    finally:
        # Preserve known ID and all discovered dynamic fields even on an
        # unexpected return path; never replace a populated result with null ID.
        if result_path.exists():
            try:
                current = read_json(result_path)
                if current.get("case_id") != case_id:
                    write_result(current.get("status", "failed"))
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
