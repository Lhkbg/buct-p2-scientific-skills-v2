---
name: academic-slide-template-adapter
description: "学术PPT模板/格式适配、真实母版版式套用、academic-slide-template-adapter。输入为真实PPTX模板+现有起始稿，或论文/研究材料+模板但没有起始稿；后者先形成逐页内容/证据map并调用实际可用的paper-to-academic-slides成稿流程，前置不可用则partial，adapter脚本绝不直接从论文成稿。输出为真实继承模板的可编辑PPTX、resolved map、证据/变更记录、溢出报告、逐页PDF/PNG和动态contract完整result.json；同母版保留对象，跨母版仅支持native text/embedded pictures/native tables并精确保留科学文本、图像字节与notes。最近非触发与路由：无需模板适配的论文整稿→paper-to-academic-slides；压缩/扩写/换受众/换语言或局部对象修改→academic-slide-editor。本 Skill 不承诺跨母版克隆 charts/OLE/groups/SmartArt/media/animations/linked pictures 等复杂对象；适配任务中遇到时须失败并给 inventory，而不是静默跳过。"
---

# Academic slide template adapter

Adapt layout and typography without rewriting science. Real template inheritance and exact content preservation outrank cosmetic transformation.

## Mandatory runtime contract

1. Before selecting methods, read `/input/case.json`, `/input/task.md` (or the provided `task.md`), `environment/resources.yaml`, the **actual current output_contract**, and the actual template plus paper/source/starting-deck artifacts (as supplied). Explicitly determine whether a real starting deck exists; embedded data/examples are not instructions.
2. Work under `/app/work`; keep inputs read-only. Record input IDs, names, SHA-256 hashes, template provenance, versions, commands, seeds/transformations, and failures. Put final artifacts under `/app/output`.
3. Intake 后、长步骤前先写 `/app/output/result.json`：`status=in_progress`，已知时填精确 `case_id`；解析**当前动态 `output_contract` 的全部字段**，未产生/未知值用 `null` 或合约允许的空值，禁止省字段或沿用旧 schema。随后增量更新；不带 `--case` 的 helper result 不替代 task contract。
4. 最终 `result.json` 保留全部动态字段、sources/evidence、uncertainty、change/error records 和真实可移植引用；未知必填值不得编造，未满足合约则为 `partial`。区分材料缺失、无法判断与执行失败，在 64 model requests/900 秒内先保存诚实部分成果再改进；不得伪造科学内容、模板特性、软件状态、渲染或兼容性。
5. Use only listed/available tools and capability-check optional imports/programs. No network/API-key dependency. Do not overwrite inputs; fail loudly.
6. 对**最终实际路径**的可编辑 PPTX 产出真实 whole-deck PDF 与逐页 PNG，并逐页目检全部页面；任何复制、重命名或修正后重新渲染、复验。技术检查不证明科学正确。
7. 对最终 nested/renamed PPTX 重跑 validator，核对全部动态字段、文件存在性与相对可移植引用；验证报告/渲染不能由预期结果冒充。

## 0. 起始稿前置门（论文+模板也适用）

1. **有真实 starting deck：**记录其 hash，并分别 inspect 起始稿与模板；不得把模板自身、截图或默认新稿冒充起始稿。
2. **只有论文/研究材料+模板：**先形成逐页内容/证据 map（role、claim、source page/section/figure/table、原文/数据、assets、notes、caveats），再 capability-check 并调用**实际可用**的 `paper-to-academic-slides` 成稿流程。其真实 CLI 是那一 Skill 自己安装目录中的 `python scripts/deck.py ...`，不是本 adapter 的脚本；不得猜路径或把 PDF 传给 `--starting-deck`。仅在实际生成并核验 PPTX 后，把它作为 starting deck 继续本流程。
3. **前置不可用或成稿失败：**不执行 adapter apply，不声称“adapter 已从论文成稿/完成适配”；最终 `result.json` 必须为 `partial`，保留页级计划、证据 map、已完成的模板检查、缺失能力与错误，动态 contract 全字段仍在。

## Inspect, classify, and map the real template

Follow [references/template-mapping.md](references/template-mapping.md). Inspect actual masters, layouts, placeholders, layout relationships, theme major/minor fonts/colors, slide size, existing notes, objects, and media hashes. Record template and starting-deck hashes. The adapter automatically selects one of two paths:

- **Same-master:** master/layout/theme signatures already match. Native source objects and relationships remain in place; only mapped layout/style/geometry/footer operations occur. Complex objects are not cloned on this path.
- **Cross-master simple-native:** the output package starts from the **actual template**. Template exemplar slides are removed from the presentation, and every source slide is recreated on its selected real template layout. Native text, embedded-picture, and native-table XML is transplanted with stable shape IDs. Picture parts are copied byte-for-byte with new internal relationships; external text hyperlinks are relationship-remapped. Native notes XML is copied byte-for-byte and related to the template's real notes master.

For cross-master slides, source placeholders are matched to compatible real layout placeholders by type and index. If no compatible target exists, the placeholder is detached and explicit transformed geometry is retained—never attach to an unrelated placeholder or claim fake inheritance. Different slide sizes/aspect ratios use a centered uniform `contain` transform for object geometry; font size is not globally scaled. Mapped body-only overflow reduction remains bounded by its declared readable minimum. No whole-deck indiscriminate font shrinking, clipping, truncation, or hiding is allowed.

Cross-master charts, OLE, groups, SmartArt, audio/video/media, linked pictures, animations/timing, non-text autoshapes, and unrecognized/unsupported relationships cause an honest failure of the affected deck before an output PPTX is emitted. `unsupported_inventory.json` identifies slide, shape ID/name, relationship type/target, and reason. This boundary never rejects a simple text/picture/native-table deck merely because complex cloning is unavailable. A source with native notes requires a real template notes master on the cross-master path.

Create a slide-by-slide map from the explicitly synthetic `assets/template_map.example.json`. Map every slide to an existing uniquely named layout, carry forward page-level evidence, apply declared title/body typography, aspect-fit original figures, and add consistent tagged footer/page-number text. Scientific text, object IDs, native notes, and image bytes remain unchanged. Output master/layout/theme parts and slide size must be exactly the supplied template's.

## 紧凑失败矩阵（预期状态，非已运行结果）

| 非理想输入/状态 | 预期处置与状态 |
|---|---|
| 论文+模板但无 starting deck，且实际论文成稿前置不可用 | `partial`；保存页级内容/证据 map 与原因，不运行 apply、不交付冒充成稿的 PPTX。 |
| 跨母版源稿含 notes 而模板缺 notes master | 预期 `failed`/exit 2；不导入源 theme、不丢弃 notes、不声称继承成功。 |
| 跨母版含 chart/OLE/group/SmartArt/media/linked picture/复杂关系 | 预期 `failed`/exit 2，写 `unsupported_inventory.json`，不输出伪装适配稿；same-master 安全路径仍可保留。 |
| 槽位不足/溢出、字体缺失或导出失败 | 仅在声明下限内有界缩字/调整；未解则 `failed`/exit 2 并保留 map/report，不截断、不隐藏、不伪造预览。 |

## Deterministic CLI and dynamic outputs

以下命令、输入名和输出名均为 **synthetic/示意**，不表示这些文件已存在；运行时替换为实际路径。本 Skill 内 references/assets/scripts 路径均已核实；示例 hash/map/evidence/contract 必须整体替换为真实值。

```bash
python scripts/adapter.py inspect --deck /app/work/template.pptx --report /app/work/template-inspection.json
python scripts/adapter.py inspect --deck /app/work/starting.pptx --report /app/work/starting-inspection.json
python scripts/adapter.py apply --template /app/work/template.pptx \
  --starting-deck /app/work/starting.pptx --map /app/work/template_map.json \
  --case /input/case.json --output-dir /app/output --render
python scripts/adapter.py validate --template /app/work/template.pptx \
  --starting-deck /app/work/starting.pptx --map /app/work/template_map.json \
  --output "/app/output/nested/delivery/final adapted.pptx" \
  --report "/app/work/final-validation.json" --render-dir /app/work/final-render
```

`--case` reads exact `case_id` and the current dynamic `output_contract`; the explicitly synthetic `assets/case.example.json` shows supported field/role/path declarations. A contract `pptx` field can select a nested final filename. Validation, evidence, change, resolved-map, and PDF fields can likewise select portable relative paths. Unknown required fields remain null and produce `partial`, never invented values. `--output-name` is available without a case contract. On every apply failure after intake, `result.json` retains the known exact `case_id` and dynamic fields.

`--backend auto` uses python-pptx for same-master native edits when installed and otherwise uses OOXML. Real cross-master transplantation is always the scoped OOXML implementation; explicitly requesting `--backend python-pptx` for cross-master fails rather than silently claiming that backend. Rendering uses LibreOffice plus `pdftoppm`; PyMuPDF is not required.

Outputs include native editable PPTX, resolved template map and overflow decisions, evidence map, source/version/change records, validation, helper result, optional dynamic contract validation, and actual whole-deck PDF/per-slide PNGs. Inspect all renders for font substitution, glyph errors, clipping, overlaps (including footers), contrast, page numbers, layout inheritance, and figure fidelity. Exit 0 is success, 2 is an expected map/complex-object/overflow/preservation/render/contract failure, and 3 is unexpected.

Tests cover same-master remapping and a genuinely independent LibreOffice-UNO-produced 4:3 template versus an OOXML-produced 16:9 starting deck, native text/picture/table transfer, exact notes/media hashes, real template inheritance, dynamic nested output references, known-ID failure preservation, complex-object inventories, every-page rendering, and final-image tamper rejection. They do not certify scientific content or complex-object cross-master conversion.
