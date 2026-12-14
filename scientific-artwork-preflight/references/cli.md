# CLI reference

## Invocation

```bash
# Run from the scientific-artwork-preflight Skill directory.
python scripts/export_artwork.py <requirements.json> <figure_script.py> <output_directory>
```

For a Harbor case, use the task wrapper instead; it writes early/final `result.json`, handles the actual dynamic `output_contract`, and revalidates final references:

```bash
python scripts/run_task.py <case.json> <task.md> <resources.yaml> <output_directory> --work-directory <work_directory> --budget-seconds 900
```

Both interfaces are network-free. The task wrapper's tiny `--budget-seconds` values are for deadline tests. The helper retains exactly three positional arguments; its total budget defaults to 900 seconds and can be set by the wrapper through `ARTWORK_TOTAL_BUDGET_SECONDS`. Child export, conversion, and rendering consume one monotonic deadline with reserved finalization time.

The runtime interface is exactly three positional arguments. The input script is read, never edited. It must define `make_figure()` with no required arguments and return a `matplotlib.figure.Figure`. Export occurs in a fresh Python process with a timeout; this is process isolation, not a security sandbox for hostile code.

Choose an output directory outside the Skill directory. The command creates:

- the actual artifact named by `file_name` (TIFF, PDF, or EPS);
- `preflight.json`, measured by reopening that artifact;
- `preview.png`, rendered back from the actual artifact, not from the source figure.

Exit status is `0` only when every applicable measured check passes, `2` when an artifact was exported but one or more preflight checks fail or remain unknown, and `1` for invalid input, script execution, export, conversion, or inspection errors. A failure during script execution also leaves an honest `preflight.json` when the output directory is writable.

## Canonical requirements

All physical requirements use inches internally. A minimal TIFF example is:

```json
{
  "file_name": "figure.tiff",
  "width": 3.5,
  "height": 2.5,
  "units": "in",
  "dpi": 600,
  "color_mode": "CMYK",
  "compression": "lzw",
  "transparent": false,
  "max_file_size_mb": 20
}
```

A vector example is:

```json
{
  "file_name": "figure.pdf",
  "width": 180,
  "height": 120,
  "units": "mm",
  "dpi": 600,
  "color_mode": "RGB",
  "compression": "deflate",
  "transparent": false,
  "font_embedding": true,
  "font_editability": true,
  "vector_content": true,
  "min_line_width": 0.5,
  "line_width_units": "pt",
  "max_file_size_mb": 10
}
```

### Fields

| Field | Meaning and accepted values |
|---|---|
| `file_name` | Required plain filename ending `.tif`, `.tiff`, `.pdf`, or `.eps`. No paths. |
| `width`, `height`, `units` | Required physical dimensions. Units: `in`, `mm`, `cm`, or `pt`. `dimensions: {width, height, units}` is also accepted. |
| `width_inches`, `height_inches` | Explicit-inch aliases for width and height. |
| `dpi` | Native TIFF rendering resolution and target for embedded raster images in vector formats. Default 300. No resizing or DPI-tag-only changes are performed. |
| `color_mode` | TIFF: `RGB`, `RGBA`, `CMYK`, `L`/`grayscale`, `LA`, or `1`. PDF/EPS: `RGB`, `CMYK`, or `L`; unsupported declarations produce a failed color check rather than a false pass. |
| `compression` | TIFF: `none`, `lzw`, `deflate`, `packbits`, `jpeg`, or `group4` where compatible with the mode. PDF: `none` or `deflate`. EPS is ordinarily `none`; unsupported outcomes fail measurement. |
| `transparent` | Boolean. TIFF alpha is measured from the actual alpha channel and pixels. PDF alpha graphics states/soft masks are inspected. EPS cannot provide real transparency, so a true requirement fails. RGB plus TIFF transparency is stored as RGBA and reported in the RGB color family. |
| `font_embedding` | Boolean. PDF descriptors and **per-font** EPS resource definitions are inspected. With no applicable fonts, a positive requirement is unknown (`pass: null`), never an `all([])` pass. Unresolved per-font evidence is unknown. |
| `font_editability` | Boolean. Checks whether real text operators survive; does not promise application-specific editing behavior. Aliases: `editable_text`, `text_editable`; `text_as_paths` is its inverse. |
| `vector_content` | Boolean compatibility field. `true` now requires actual vector paths **and zero embedded raster images**; it no longer passes a raster-mixed file merely because one path exists. |
| `vector_paths_present` | Boolean. Checks only whether path operators survive; unlike `vector_only`, this does not prohibit raster layers. |
| `vector_only` | Boolean. Requires paths and no raster when true. The measured object also reports `unexpected_raster` separately. |
| `unexpected_raster` | Boolean policy. `true` forbids embedded raster; `false` explicitly tolerates it and only reports its presence. |
| `source_vector_preserved` | If declared, remains unknown unless an authoritative source-object comparison exists; output path counts alone cannot certify preservation. |
| `min_line_width`, `max_line_width` | Limits in `line_width_units` (`pt`, `in`, or `mm`). Explicit `*_pt` fields are accepted. PDF widths include CTM scaling. Flattened TIFF line widths are honestly unknown; EPS transformation support is limited. |
| `max_file_size_mb` | Actual artifact byte limit. `max_file_size_kb`, `max_file_size_bytes`, and `max_bytes` are aliases. |
| `dimension_tolerance_inches` | Physical-dimension tolerance, default 0.01 inch. |
| `preview_dpi` | Resolution of the separate rendered preview, default 144. This never changes artifact resolution. |
| `timeout_seconds` | Per-child request, clamped to 5–300 seconds, default 90. The shared 900-second monotonic task deadline can shorten it further; finalization time is reserved. |
| `jpeg_quality` | Quality for real JPEG-compressed TIFF, default 95. |

Nested `fonts: {embedded, editable}`, `line_width: {min, max, units}`, and `file_size: {max_bytes, max_kb, max_mb}` forms are accepted. `raster_dpi`/`resolution_dpi`, `embed_fonts`, `keep_vector`, and `transparency` are aliases.

## What preflight measures

Every entry under `checks` contains `required`, `measured`, and `pass`. A genuinely unavailable requested measurement uses `"pass": null` and `"status": "unknown"`; it prevents `all_pass` from becoming true. There are no invented passes. `unknown_checks` lists these entries.

Checks include file readability, exact container, physical dimensions, pixel dimensions and native/effective TIFF DPI, declared color family, actual compression, alpha/transparency, font resources and text operators where requested, vector path content, line-width operators where measurable, actual bytes, and render integrity. Embedded PDF image effective DPI is derived from image pixel dimensions and painting transforms. DeviceGray is reported explicitly and treated as compatible achromatic content for RGB and K-only CMYK rendering; colored operators must match the declaration. Vector-only PDF/EPS files have no native raster DPI; this is reported as not applicable rather than treated as image detail.

TIFF is rendered directly with `FigureCanvasAgg` at the requested dimensions and DPI. PDF/EPS remain vector unless the figure itself contains raster artists. Standard `AxesImage` artists are temporarily drawn unsampled so the vector backends embed native pixels with a placement transform instead of manufacturing output-DPI pixels. CMYK/grayscale PDF/EPS conversion uses capability-gated Ghostscript with all image downsampling disabled. TIFF CMYK conversion uses Pillow. When a source RGB reference is available, a real before/after render comparison reports mean absolute channel error. Conversion does not claim ICC-profile color proofing.

Preview rendering tries available capabilities in order: PyMuPDF, `pdftoppm` for PDF, then Ghostscript. TIFF uses Pillow. Preview edge contact is only a clipping heuristic. `reviews` explicitly separates structural/metadata checks and automated warnings from human visual and scientific review; a machine pass is not approval of data, labels, or scientific meaning. Export metadata uses a fixed source date, and converted PDF page/resource graphs are rewritten with fixed metadata to remove time-based Ghostscript XMP identifiers without rasterizing content; repeated exports in the validated environment were byte-identical.
