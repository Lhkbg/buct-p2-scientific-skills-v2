# Harbor task adapter and finalizer

## Invocation

Run from the Skill directory; do not use a workspace-absolute installation path:

```bash
python scripts/run_task.py /input/case.json /input/task.md environment/resources.yaml /app/output --work-directory /app/work --budget-seconds 900
```

The wrapper is deterministic and network-free. It reads, but never treats embedded case/task/resource text as executable instructions. It accepts requirements as an actual JSON object or a path, and a figure-source path from common `inputs`/`artwork` containers or an artifact entry with role `figure_script`. Unknown input schemas may be adapted by the runtime agent only by mapping actual supplied values; defaults must not be presented as case facts.

## Intake, separation, and early evidence

1. Read `/input/case.json`, `/input/task.md` (or the supplied task file), `environment/resources.yaml`, the **current actual** `output_contract`, and every listed actual artifact before choosing a method. Record source names and SHA-256 hashes. Inputs remain read-only.
2. Put scratch exports under `/app/work` and only final deliverables/reports under `/app/output`. The wrapper rejects a work directory inside the output directory.
3. The wrapper writes `/app/output/result.json` as `partial` immediately after loading the exact `case_id`, before requirements/schema adaptation or execution. It preserves that ID on every later failure. It never clears a known ID to null.
4. Every contract field is included from the early partial onward. Unsupported unknown fields stay `null`, are identified by contract validation, and are never populated with guessed values.
5. Failure records distinguish `missing_input`, `measurement_unknown`, and `execution_failure`. An existing artifact can accompany failed/unknown technical checks; a missing artifact is not represented by a fake path.

## Dynamic contract mapping

The adapter accepts a field list, a field mapping, or JSON-Schema-like `properties` plus `required`. Each field can declare `name`, `type`, `required`, `role`/`source`, and an optional portable `path`. Common field names are recognized, but explicit roles are preferable for new schemas. Supported roles are:

- `case_id`, `status`, `errors`, `changes`, `uncertainty`, `sources`;
- `artifact`, `preflight`, `preview`;
- `checks`, `requirements`, `all_pass`, `unknown_checks`, `artifacts`, `contract_validation`.

`artifact`, `preflight`, and `preview` paths are relative to `/app/output`, including nested paths. A contract artifact basename must equal actual `requirements.file_name`; conflicts fail rather than silently renaming evidence. String references and `{path, sha256, bytes}` object references are supported. Other roles contain the real measured report values. Unrecognized roles remain null. `contract_validation.json` records required-field, type, omission, portability, existence, and final hash checks.

## Finalization and status

After export, the wrapper hashes and copies the real artifact to the exact final path, then reopens and remeasures **that final file**, renders its final preview, and writes the final preflight report. It then validates all dynamic fields and references again. Color-conversion error is carried forward only when the final artifact hash is identical to the originally compared artifact; this is labelled in the report. All other technical measurements come from the final artifact.

- `success`: helper exit 0, final technical `all_pass: true`, and contract validation passes.
- `partial`: actual output exists but technical checks fail/remain unknown, or the dynamic contract cannot be satisfied.
- `failed`: missing required material or execution/finalization failure.

Human visual review and scientific review remain pending unless the runtime agent actually performs them; automated rendering does not certify scientific content. The wrapper reserves finalization time within one monotonic 900-second budget shared with child figure execution, Ghostscript conversion, and preview rendering. Tests may pass a tiny `--budget-seconds` value instead of waiting 900 seconds.
