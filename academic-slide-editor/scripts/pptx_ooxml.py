#!/usr/bin/env python3
"""Dependency-light OOXML helpers used by this standalone Skill.

The production CLI prefers python-pptx.  These helpers provide inspection,
rendering, and a deliberately small editable-PPTX fallback for environments
where python-pptx is unavailable.  They never redraw quantitative assets.
"""
from __future__ import annotations

import hashlib
import io
import json
import math
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import shutil
import subprocess
import tempfile
import zipfile
import xml.etree.ElementTree as ET
from html import escape

P = "http://schemas.openxmlformats.org/presentationml/2006/main"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
REL = "http://schemas.openxmlformats.org/package/2006/relationships"
CT = "http://schemas.openxmlformats.org/package/2006/content-types"
RT = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
EMU = 914400
for prefix, uri in (("p", P), ("a", A), ("r", R)):
    ET.register_namespace(prefix, uri)
ET.register_namespace("", REL)


class ToolError(Exception):
    """Expected input, capability, preservation, or validation failure."""


def require(condition, message):
    if not condition:
        raise ToolError(message)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def write_json(path: Path, value) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2,
                               sort_keys=True) + "\n", encoding="utf-8")


def load_json(path: Path):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ToolError(f"Cannot read JSON {path}: {exc}") from exc
    require(isinstance(value, dict), f"JSON root must be an object: {path}")
    return value


def xml(data):
    return ET.tostring(data, encoding="utf-8", xml_declaration=True)


def parse(data: bytes):
    try:
        return ET.fromstring(data)
    except ET.ParseError as exc:
        raise ToolError(f"Invalid OOXML XML: {exc}") from exc


def content_types_xml(root):
    """Serialize OPC content types with the default namespace required by LO."""
    ET.register_namespace("", CT)
    data = xml(root)
    ET.register_namespace("", REL)
    return data


def q(ns, tag):
    return f"{{{ns}}}{tag}"


def canonical_xml_hash(node):
    """Stable hash for semantic XML comparison across serializer backends."""
    data = ET.tostring(node, encoding="utf-8")
    try:
        data = ET.canonicalize(xml_data=data).encode("utf-8")
    except (AttributeError, ET.ParseError):
        pass
    return hashlib.sha256(data).hexdigest()


def semantic_part_hash(name, data):
    if name.endswith((".xml", ".rels")) or name == "[Content_Types].xml":
        try:
            return canonical_xml_hash(parse(data))
        except ToolError:
            pass
    return hashlib.sha256(data).hexdigest()


def rels_name(part: str) -> str:
    directory, name = posixpath.split(part)
    return posixpath.join(directory, "_rels", name + ".rels")


def resolve_target(source_part: str, target: str) -> str:
    if target.startswith("/"):
        return target.lstrip("/")
    return posixpath.normpath(posixpath.join(posixpath.dirname(source_part), target))


def relative_target(source_part: str, target_part: str) -> str:
    return posixpath.relpath(target_part, posixpath.dirname(source_part))


def read_rels(parts: dict[str, bytes], part: str):
    name = rels_name(part)
    root = parse(parts.get(name, b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>'))
    return root


def relationship_map(parts: dict[str, bytes], part: str):
    root = read_rels(parts, part)
    return {r.get("Id"): {"type": r.get("Type"), "target": r.get("Target"),
                          "target_mode": r.get("TargetMode"),
                          "part": resolve_target(part, r.get("Target", ""))}
            for r in root.findall(q(REL, "Relationship"))}


def put_rels(parts: dict[str, bytes], part: str, root) -> None:
    parts[rels_name(part)] = xml(root)


def add_relationship(parts: dict[str, bytes], part: str, rel_type: str,
                     target: str, rel_id: str | None = None):
    root = read_rels(parts, part)
    used = {r.get("Id") for r in root.findall(q(REL, "Relationship"))}
    if rel_id is None:
        n = 1
        while f"rId{n}" in used:
            n += 1
        rel_id = f"rId{n}"
    require(rel_id not in used, f"Duplicate relationship {rel_id} on {part}")
    ET.SubElement(root, q(REL, "Relationship"), {
        "Id": rel_id, "Type": rel_type, "Target": target})
    put_rels(parts, part, root)
    return rel_id


def zip_parts(path: Path):
    try:
        with zipfile.ZipFile(path) as z:
            require(z.testzip() is None, f"Corrupt ZIP member in {path}")
            return {n: z.read(n) for n in z.namelist() if not n.endswith("/")}
    except (OSError, zipfile.BadZipFile) as exc:
        raise ToolError(f"Cannot open PPTX {path}: {exc}") from exc


def save_parts(path: Path, parts: dict[str, bytes]):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for name in sorted(parts):
            info = zipfile.ZipInfo(name, (2000, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            z.writestr(info, parts[name])
    tmp.replace(path)


def emu(inches):
    return str(int(round(float(inches) * EMU)))


def clean_text(value):
    text = str(value)
    require(not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", text),
            "Text contains an XML-forbidden control character")
    return text


def run_xml(text, size=20, bold=False, color="222222", font="Aptos"):
    lines = clean_text(text).split("\n")
    out = []
    for i, line in enumerate(lines):
        if i:
            out.append("<a:br/>")
        out.append(
            f'<a:r><a:rPr lang="en-US" sz="{int(round(size*100))}"'
            f'{" b=\"1\"" if bold else ""} dirty="0">'
            f'<a:solidFill><a:srgbClr val="{escape(color)}"/></a:solidFill>'
            f'<a:latin typeface="{escape(font)}"/><a:ea typeface="{escape(font)}"/>'
            f'</a:rPr><a:t>{escape(line)}</a:t></a:r>')
    return "".join(out)


def tx_body(paragraphs, size=20, color="222222", font="Aptos", bullet=False,
            bold=False, margin=45720):
    if isinstance(paragraphs, str):
        paragraphs = [paragraphs]
    body = []
    for item in paragraphs:
        if isinstance(item, dict):
            text = item.get("text", "")
            psz = item.get("font_size", size)
            pcolor = item.get("color", color)
            pbold = item.get("bold", bold)
            is_bullet = item.get("bullet", bullet)
        else:
            text, psz, pcolor, pbold, is_bullet = item, size, color, bold, bullet
        bu = '<a:buChar char="•"/>' if is_bullet else "<a:buNone/>"
        mar = ' marL="285750" indent="-171450"' if is_bullet else ' marL="0" indent="0"'
        body.append(f'<a:p><a:pPr{mar}>{bu}</a:pPr>'
                    f'{run_xml(text, psz, pbold, pcolor, font)}<a:endParaRPr lang="en-US"/></a:p>')
    return (f'<p:txBody><a:bodyPr wrap="square" lIns="{margin}" tIns="{margin}" '
            f'rIns="{margin}" bIns="{margin}" anchor="t"/><a:lstStyle/>'
            + "".join(body) + "</p:txBody>")


def text_shape(shape_id, name, bbox, paragraphs, size=20, color="222222",
               font="Aptos", bullet=False, bold=False, placeholder=None,
               descr=None):
    x, y, w, h = bbox
    ph = ""
    if placeholder:
        ph = f'<p:ph type="{escape(placeholder)}" idx="{1 if placeholder == "body" else 0}"/>'
    description = f' descr="{escape(clean_text(descr))}"' if descr else ""
    return (f'<p:sp><p:nvSpPr><p:cNvPr id="{shape_id}" name="{escape(name)}"{description}/>'
            f'<p:cNvSpPr txBox="1"/><p:nvPr>{ph}</p:nvPr></p:nvSpPr>'
            f'<p:spPr><a:xfrm><a:off x="{emu(x)}" y="{emu(y)}"/>'
            f'<a:ext cx="{emu(w)}" cy="{emu(h)}"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'
            f'<a:noFill/><a:ln><a:noFill/></a:ln></p:spPr>'
            f'{tx_body(paragraphs, size, color, font, bullet, bold)}</p:sp>')


def image_dimensions(data: bytes):
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            return im.size
    except Exception:
        # PNG fallback without Pillow.
        if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
            return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
        raise ToolError("Cannot determine image dimensions; install Pillow or use PNG")


def contain_bbox(native_size, bbox):
    pw, ph = native_size
    require(pw > 0 and ph > 0, "Image dimensions must be positive")
    x, y, w, h = map(float, bbox)
    require(w > 0 and h > 0, "Figure bounding box must have positive dimensions")
    scale = min(w / pw, h / ph)
    nw, nh = pw * scale, ph * scale
    return [x + (w - nw) / 2, y + (h - nh) / 2, nw, nh]


def picture_shape(shape_id, name, bbox, rel_id, descr=""):
    x, y, w, h = bbox
    return (f'<p:pic><p:nvPicPr><p:cNvPr id="{shape_id}" name="{escape(name)}" '
            f'descr="{escape(clean_text(descr))}"/><p:cNvPicPr><a:picLocks noChangeAspect="1"/></p:cNvPicPr>'
            f'<p:nvPr/></p:nvPicPr><p:blipFill><a:blip r:embed="{rel_id}"/>'
            f'<a:stretch><a:fillRect/></a:stretch></p:blipFill><p:spPr>'
            f'<a:xfrm><a:off x="{emu(x)}" y="{emu(y)}"/><a:ext cx="{emu(w)}" cy="{emu(h)}"/></a:xfrm>'
            f'<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr></p:pic>')


def table_shape(shape_id, name, bbox, rows, font_size=16):
    require(isinstance(rows, list) and rows and all(isinstance(r, list) for r in rows),
            "Table asset rows must be a nonempty array of arrays")
    cols = len(rows[0])
    require(cols > 0 and all(len(r) == cols for r in rows), "Table rows must have equal nonzero columns")
    x, y, w, h = bbox
    widths = [int(round(float(w) * EMU / cols))] * cols
    heights = [int(round(float(h) * EMU / len(rows)))] * len(rows)
    grid = "".join(f'<a:gridCol w="{v}"/>' for v in widths)
    trs = []
    for ri, row in enumerate(rows):
        cells = []
        for value in row:
            cells.append('<a:tc><a:txBody><a:bodyPr/><a:lstStyle/><a:p><a:r>'
                         f'<a:rPr lang="en-US" sz="{int(font_size*100)}" dirty="0"/>'
                         f'<a:t>{escape(clean_text(value))}</a:t></a:r></a:p></a:txBody>'
                         '<a:tcPr marL="45720" marR="45720" marT="27432" marB="27432">'
                         '<a:lnL><a:solidFill><a:srgbClr val="B7C3D0"/></a:solidFill></a:lnL>'
                         '<a:lnR><a:solidFill><a:srgbClr val="B7C3D0"/></a:solidFill></a:lnR>'
                         '<a:lnT><a:solidFill><a:srgbClr val="B7C3D0"/></a:solidFill></a:lnT>'
                         '<a:lnB><a:solidFill><a:srgbClr val="B7C3D0"/></a:solidFill></a:lnB>'
                         '</a:tcPr></a:tc>')
        trs.append(f'<a:tr h="{heights[ri]}">' + "".join(cells) + "</a:tr>")
    return (f'<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="{shape_id}" name="{escape(name)}"/>'
            '<p:cNvGraphicFramePr><a:graphicFrameLocks noGrp="1"/></p:cNvGraphicFramePr><p:nvPr/>'
            '</p:nvGraphicFramePr><p:xfrm><a:off x="'+emu(x)+'" y="'+emu(y)+'"/>'
            '<a:ext cx="'+emu(w)+'" cy="'+emu(h)+'"/></p:xfrm><a:graphic><a:graphicData '
            'uri="http://schemas.openxmlformats.org/drawingml/2006/table"><a:tbl>'
            '<a:tblPr firstRow="1" bandRow="1"><a:tableStyleId>{5C22544A-7EE6-4342-B048-85BDC9FD1C3A}</a:tableStyleId></a:tblPr>'
            f'<a:tblGrid>{grid}</a:tblGrid>{"".join(trs)}</a:tbl></a:graphicData></a:graphic></p:graphicFrame>')


def _package_scaffold(width, height):
    parts = {}
    overrides = [
        ("/ppt/presentation.xml", "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"),
        ("/ppt/slideMasters/slideMaster1.xml", "application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml"),
        ("/ppt/slideLayouts/slideLayout1.xml", "application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml"),
        ("/ppt/slideLayouts/slideLayout2.xml", "application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml"),
        ("/ppt/theme/theme1.xml", "application/vnd.openxmlformats-officedocument.theme+xml"),
        ("/ppt/notesMasters/notesMaster1.xml", "application/vnd.openxmlformats-officedocument.presentationml.notesMaster+xml"),
        ("/ppt/presProps.xml", "application/vnd.openxmlformats-officedocument.presentationml.presProps+xml"),
        ("/ppt/viewProps.xml", "application/vnd.openxmlformats-officedocument.presentationml.viewProps+xml"),
        ("/ppt/tableStyles.xml", "application/vnd.openxmlformats-officedocument.presentationml.tableStyles+xml"),
        ("/docProps/core.xml", "application/vnd.openxmlformats-package.core-properties+xml"),
        ("/docProps/app.xml", "application/vnd.openxmlformats-officedocument.extended-properties+xml"),
    ]
    ct = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
          '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
          '<Default Extension="xml" ContentType="application/xml"/>',
          '<Default Extension="png" ContentType="image/png"/><Default Extension="jpg" ContentType="image/jpeg"/>',
          '<Default Extension="jpeg" ContentType="image/jpeg"/>']
    ct += [f'<Override PartName="{n}" ContentType="{t}"/>' for n, t in overrides]
    ct.append("</Types>")
    parts["[Content_Types].xml"] = "".join(ct).encode()
    parts["_rels/.rels"] = b'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="ppt/presentation.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/><Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/></Relationships>'''
    parts["docProps/core.xml"] = b'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?><cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"><dc:title>Source-evidenced academic slides</dc:title><dc:creator>paper-to-academic-slides deterministic helper</dc:creator><dcterms:created xsi:type="dcterms:W3CDTF">2000-01-01T00:00:00Z</dcterms:created></cp:coreProperties>'''
    parts["docProps/app.xml"] = b'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"><Application>python-pptx/OOXML helper</Application></Properties>'''
    parts["ppt/theme/theme1.xml"] = b'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?><a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="Academic"><a:themeElements><a:clrScheme name="Academic"><a:dk1><a:srgbClr val="17202A"/></a:dk1><a:lt1><a:srgbClr val="FFFFFF"/></a:lt1><a:dk2><a:srgbClr val="1F4E79"/></a:dk2><a:lt2><a:srgbClr val="EAF0F6"/></a:lt2><a:accent1><a:srgbClr val="1F4E79"/></a:accent1><a:accent2><a:srgbClr val="C00000"/></a:accent2><a:accent3><a:srgbClr val="548235"/></a:accent3><a:accent4><a:srgbClr val="8064A2"/></a:accent4><a:accent5><a:srgbClr val="2E75B6"/></a:accent5><a:accent6><a:srgbClr val="BF8F00"/></a:accent6><a:hlink><a:srgbClr val="0563C1"/></a:hlink><a:folHlink><a:srgbClr val="954F72"/></a:folHlink></a:clrScheme><a:fontScheme name="Academic"><a:majorFont><a:latin typeface="Aptos Display"/><a:ea typeface=""/><a:cs typeface=""/></a:majorFont><a:minorFont><a:latin typeface="Aptos"/><a:ea typeface=""/><a:cs typeface=""/></a:minorFont></a:fontScheme><a:fmtScheme name="Academic"><a:fillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:gradFill rotWithShape="1"><a:gsLst><a:gs pos="0"><a:schemeClr val="phClr"/></a:gs><a:gs pos="100000"><a:schemeClr val="phClr"/></a:gs></a:gsLst><a:lin ang="5400000" scaled="0"/></a:gradFill><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:fillStyleLst><a:lnStyleLst><a:ln w="6350"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln><a:ln w="12700"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln><a:ln w="19050"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln></a:lnStyleLst><a:effectStyleLst><a:effectStyle><a:effectLst/></a:effectStyle><a:effectStyle><a:effectLst/></a:effectStyle><a:effectStyle><a:effectLst/></a:effectStyle></a:effectStyleLst><a:bgFillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:bgFillStyleLst></a:fmtScheme></a:themeElements></a:theme>'''
    layout = '''<p:sldLayout xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" type="{kind}" preserve="1"><p:cSld name="{name}"><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr></p:spTree></p:cSld><p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sldLayout>'''
    parts["ppt/slideLayouts/slideLayout1.xml"] = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' + layout.format(kind="obj", name="Title and Content")).encode()
    parts["ppt/slideLayouts/slideLayout2.xml"] = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' + layout.format(kind="blank", name="Blank")).encode()
    for i in (1, 2):
        parts[f"ppt/slideLayouts/_rels/slideLayout{i}.xml.rels"] = b'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="../slideMasters/slideMaster1.xml"/></Relationships>'''
    parts["ppt/slideMasters/slideMaster1.xml"] = b'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?><p:sldMaster xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><p:cSld><p:bg><p:bgPr><a:solidFill><a:schemeClr val="lt1"/></a:solidFill><a:effectLst/></p:bgPr></p:bg><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr></p:spTree></p:cSld><p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/><p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/><p:sldLayoutId id="2147483650" r:id="rId2"/></p:sldLayoutIdLst><p:txStyles><p:titleStyle><a:lvl1pPr><a:defRPr sz="3200" b="1"/></a:lvl1pPr></p:titleStyle><p:bodyStyle><a:lvl1pPr><a:defRPr sz="2000"/></a:lvl1pPr></p:bodyStyle><p:otherStyle><a:lvl1pPr><a:defRPr sz="1800"/></a:lvl1pPr></p:otherStyle></p:txStyles></p:sldMaster>'''
    parts["ppt/slideMasters/_rels/slideMaster1.xml.rels"] = b'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout2.xml"/><Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" Target="../theme/theme1.xml"/></Relationships>'''
    parts["ppt/notesMasters/notesMaster1.xml"] = b'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?><p:notesMaster xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><p:cSld><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr></p:spTree></p:cSld><p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/><p:notesStyle><a:lvl1pPr><a:defRPr sz="1200"/></a:lvl1pPr></p:notesStyle></p:notesMaster>'''
    parts["ppt/notesMasters/_rels/notesMaster1.xml.rels"] = b'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" Target="../theme/theme1.xml"/></Relationships>'''
    parts["ppt/presProps.xml"] = b'<?xml version="1.0"?><p:presentationPr xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"/>'
    parts["ppt/viewProps.xml"] = b'<?xml version="1.0"?><p:viewPr xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"/>'
    parts["ppt/tableStyles.xml"] = b'<?xml version="1.0"?><a:tblStyleLst xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" def="{5C22544A-7EE6-4342-B048-85BDC9FD1C3A}"/>'
    return parts


def build_ooxml_deck(spec: dict, output: Path, asset_root: Path):
    """Build a small native PPTX with editable text/tables and original images."""
    slides = spec["slides"]
    width = float(spec.get("slide_width_in", 13.333333))
    height = float(spec.get("slide_height_in", 7.5))
    parts = _package_scaffold(width, height)
    ctroot = parse(parts["[Content_Types].xml"])
    resolved = []
    slide_ids = []
    for sn, slide in enumerate(slides, 1):
        spart = f"ppt/slides/slide{sn}.xml"
        npart = f"ppt/notesSlides/notesSlide{sn}.xml"
        for part, typ in ((spart, "slide"), (npart, "notesSlide")):
            ET.SubElement(ctroot, q(CT, "Override"), {
                "PartName": "/" + part,
                "ContentType": f"application/vnd.openxmlformats-officedocument.presentationml.{typ}+xml"})
        shapes = []
        shape_records = []
        sid = 2
        title_bbox = slide.get("title_bbox", [0.65, 0.38, 12.0, 0.85])
        shapes.append(text_shape(sid, "assertion-title", title_bbox, slide["title"],
                                 size=slide.get("title_font_size", 28), bold=True,
                                 color="17365D", placeholder="title"))
        shape_records.append({"shape_id": sid, "name": "assertion-title", "role": "title"})
        sid += 1
        bullets = slide.get("bullets", [])
        if bullets:
            bbox = slide.get("body_bbox", [0.72, 1.48, 5.65, 4.95] if slide.get("assets") else [0.8, 1.55, 11.75, 4.8])
            paras = [{"text": b, "bullet": True, "font_size": slide.get("body_font_size", 20)} for b in bullets]
            shapes.append(text_shape(sid, "evidence-body", bbox, paras,
                                     size=slide.get("body_font_size", 20), placeholder="body"))
            shape_records.append({"shape_id": sid, "name": "evidence-body", "role": "body"})
            sid += 1
        assets = slide.get("assets", [])
        asset_boxes = slide.get("asset_bboxes", [])
        for ai, asset in enumerate(assets):
            bbox = asset.get("bbox") or (asset_boxes[ai] if ai < len(asset_boxes) else [6.65, 1.5, 5.95, 4.6])
            kind = asset.get("kind", "figure")
            if kind == "figure":
                source = Path(asset["path"])
                if not source.is_absolute():
                    source = asset_root / source
                require(source.is_file(), f"Figure asset missing: {source}")
                data = source.read_bytes()
                ext = source.suffix.lower().lstrip(".")
                if ext == "jpeg":
                    ext = "jpg"
                require(ext in {"png", "jpg"}, "OOXML fallback supports original PNG/JPEG figures only")
                media = f"ppt/media/slide{sn}-figure{ai+1}.{ext}"
                parts[media] = data
                rid = add_relationship(parts, spart, RT + "/image", relative_target(spart, media))
                fitted = contain_bbox(image_dimensions(data), bbox)
                descr = asset.get("alt_text", "Original quantitative figure") + " | evidence: " + ",".join(asset.get("evidence_ids", []))
                shapes.append(picture_shape(sid, f"original-figure-{ai+1}", fitted, rid, descr))
                shape_records.append({"shape_id": sid, "name": f"original-figure-{ai+1}",
                                      "role": "figure", "source_path": str(source),
                                      "source_sha256": sha256(source), "bbox": fitted,
                                      "native_size": image_dimensions(data)})
                sid += 1
            elif kind == "table":
                shapes.append(table_shape(sid, f"source-table-{ai+1}", bbox, asset["rows"],
                                          asset.get("font_size", 15)))
                shape_records.append({"shape_id": sid, "name": f"source-table-{ai+1}", "role": "table"})
                sid += 1
            elif kind == "equation":
                require(asset.get("text"), "Equation asset needs literal source text or use a source crop")
                shapes.append(text_shape(sid, f"source-equation-{ai+1}", bbox, asset["text"],
                                         size=asset.get("font_size", 20), font="Cambria Math"))
                shape_records.append({"shape_id": sid, "name": f"source-equation-{ai+1}",
                                      "role": "equation", "literal_source_text": asset["text"]})
                sid += 1
            else:
                raise ToolError(f"Unsupported asset kind: {kind}")
            if asset.get("caption"):
                cap_bbox = [bbox[0], min(height - 0.65, bbox[1] + bbox[3] + 0.06), bbox[2], 0.45]
                shapes.append(text_shape(sid, f"source-caption-{ai+1}", cap_bbox, asset["caption"],
                                         size=12, color="44546A"))
                shape_records.append({"shape_id": sid, "name": f"source-caption-{ai+1}", "role": "caption"})
                sid += 1
        evidence = slide.get("evidence", [])
        labels = []
        for ev in evidence:
            bits = []
            if ev.get("paper_page") is not None:
                bits.append(f"p.{ev['paper_page']}")
            if ev.get("section"):
                bits.append(str(ev["section"]))
            if ev.get("figure"):
                bits.append("Fig. " + str(ev["figure"]))
            if ev.get("table"):
                bits.append("Table " + str(ev["table"]))
            labels.append("; ".join(bits) or ev.get("source_id", "source"))
        footer = f"{sn} | " + " | ".join(labels)
        shapes.append(text_shape(sid, "evidence-footer", [0.65, height - 0.42, width - 1.3, 0.25],
                                 footer, size=9, color="667788"))
        shape_records.append({"shape_id": sid, "name": "evidence-footer", "role": "evidence_footer"})
        slide_xml = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                     '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                     'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
                     'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                     '<p:cSld><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/>'
                     '</p:nvGrpSpPr><p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/>'
                     '<a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>'
                     + "".join(shapes) + '</p:spTree></p:cSld><p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sld>')
        parts[spart] = slide_xml.encode()
        add_relationship(parts, spart, RT + "/slideLayout", "../slideLayouts/slideLayout1.xml")
        add_relationship(parts, spart, RT + "/notesSlide", relative_target(spart, npart))
        notes_sections = [slide.get("notes", "")]
        if slide.get("transition"):
            notes_sections.append("Transition: " + slide["transition"])
        if slide.get("caveats"):
            notes_sections.append("Caveats: " + " ".join(slide["caveats"]))
        notes_sections.append("Evidence mapping:\n" + json.dumps(evidence, ensure_ascii=False, indent=2))
        notes_text = "\n\n".join(x for x in notes_sections if x)
        notes_shape = text_shape(3, "Notes Placeholder", [0.8, 3.9, 5.0, 3.0], notes_text,
                                 size=12, placeholder="body")
        notes_xml = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                     '<p:notes xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                     'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
                     'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><p:cSld><p:spTree>'
                     '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
                     '<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>'
                     + notes_shape + '</p:spTree></p:cSld><p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:notes>')
        parts[npart] = notes_xml.encode()
        add_relationship(parts, npart, RT + "/notesMaster", "../notesMasters/notesMaster1.xml")
        add_relationship(parts, npart, RT + "/slide", relative_target(npart, spart))
        slide_ids.append((sn, spart))
        resolved.append({"slide": sn, "id": slide.get("id", f"slide-{sn}"),
                         "layout": "Title and Content", "shapes": shape_records,
                         "native_notes": True, "evidence": evidence})
    pres_rels = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">']
    pres_rels += [
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="slideMasters/slideMaster1.xml"/>',
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesMaster" Target="notesMasters/notesMaster1.xml"/>',
        '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/presProps" Target="presProps.xml"/>',
        '<Relationship Id="rId4" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/viewProps" Target="viewProps.xml"/>',
        '<Relationship Id="rId5" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/tableStyles" Target="tableStyles.xml"/>']
    sldids = []
    for i, (sn, spart) in enumerate(slide_ids, 6):
        pres_rels.append(f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide{sn}.xml"/>')
        sldids.append(f'<p:sldId id="{255+sn}" r:id="rId{i}"/>')
    pres_rels.append('</Relationships>')
    parts["ppt/_rels/presentation.xml.rels"] = "".join(pres_rels).encode()
    parts["ppt/presentation.xml"] = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/></p:sldMasterIdLst>'
        '<p:notesMasterIdLst><p:notesMasterId id="2147483647" r:id="rId2"/></p:notesMasterIdLst>'
        '<p:sldIdLst>' + "".join(sldids) + '</p:sldIdLst>'
        f'<p:sldSz cx="{emu(width)}" cy="{emu(height)}"/><p:notesSz cx="{emu(7.5)}" cy="{emu(10)}"/>'
        '<p:defaultTextStyle><a:defPPr><a:defRPr lang="en-US"/></a:defPPr></p:defaultTextStyle></p:presentation>').encode()
    parts["[Content_Types].xml"] = content_types_xml(ctroot)
    save_parts(output, parts)
    return resolved


def _shape_record(node, slide_part, parts):
    cnv = node.find(".//" + q(P, "cNvPr"))
    if cnv is None:
        return None
    try:
        shape_id = int(cnv.get("id"))
    except (TypeError, ValueError):
        shape_id = None
    kind = {"sp": "text", "pic": "picture", "graphicFrame": "graphicFrame",
            "grpSp": "group", "cxnSp": "connector"}.get(node.tag.rsplit("}", 1)[-1], "other")
    xfrm = node.find("./" + q(P, "spPr") + "/" + q(A, "xfrm"))
    if xfrm is None:
        xfrm = node.find("./" + q(P, "xfrm"))
    if xfrm is None:
        xfrm = node.find(".//" + q(A, "xfrm"))
    bbox = None
    if xfrm is not None:
        off, ext = xfrm.find(q(A, "off")), xfrm.find(q(A, "ext"))
        if off is None:
            off = xfrm.find(q(P, "off"))
        if ext is None:
            ext = xfrm.find(q(P, "ext"))
        if off is not None and ext is not None:
            bbox = [int(off.get("x", 0))/EMU, int(off.get("y", 0))/EMU,
                    int(ext.get("cx", 0))/EMU, int(ext.get("cy", 0))/EMU]
    texts = []
    tx = node.find("./" + q(P, "txBody"))
    search = tx if tx is not None else node
    for para in search.findall(".//" + q(A, "p")):
        pieces = []
        for child in para.iter():
            if child.tag == q(A, "t") and child.text:
                pieces.append(child.text)
            elif child.tag == q(A, "br"):
                pieces.append("\n")
        texts.append("".join(pieces))
    ph = node.find(".//" + q(P, "ph"))
    blip = node.find(".//" + q(A, "blip"))
    record = {"shape_id": shape_id, "name": cnv.get("name"), "descr": cnv.get("descr"),
              "type": kind, "bbox": bbox, "text": "\n".join(texts),
              "placeholder": dict(ph.attrib) if ph is not None else None,
              "xml_sha256": canonical_xml_hash(node)}
    runs = []
    for pi, para in enumerate(search.findall(".//" + q(A, "p"))):
        for ri, run in enumerate(para.findall(".//" + q(A, "r")) + para.findall(".//" + q(A, "fld"))):
            rpr = run.find(q(A, "rPr"))
            runs.append({"paragraph": pi, "run": ri,
                         "text": "".join(t.text or "" for t in run.findall(".//" + q(A, "t"))),
                         "rpr_sha256": canonical_xml_hash(rpr) if rpr is not None else None})
    record["runs"] = runs
    table = node.find(".//" + q(A, "tbl"))
    if table is not None:
        rows = []
        for tr in table.findall(q(A, "tr")):
            row = []
            for tc in tr.findall(q(A, "tc")):
                paras = []
                for para in tc.findall(".//" + q(A, "p")):
                    paras.append("".join(t.text or "" for t in para.findall(".//" + q(A, "t"))))
                row.append("\n".join(paras))
            rows.append(row)
        record["table_rows"] = rows
    if blip is not None:
        rid = blip.get(q(R, "embed"))
        record["image_relationship"] = rid
        if rid:
            rels = relationship_map(parts, slide_part)
            if rid in rels:
                record["image_part"] = rels[rid]["part"]
                data = parts.get(rels[rid]["part"], b"")
                record["image_sha256"] = hashlib.sha256(data).hexdigest()
                try:
                    record["native_size"] = image_dimensions(data)
                except ToolError:
                    pass
    if kind == "graphicFrame":
        uri = node.find(".//" + q(A, "graphicData"))
        record["graphic_uri"] = uri.get("uri") if uri is not None else None
    return record


def inspect_pptx(path: Path):
    path = Path(path)
    require(path.is_file(), f"PPTX missing: {path}")
    parts = zip_parts(path)
    require("ppt/presentation.xml" in parts, f"Not a PPTX package: {path}")
    pres = parse(parts["ppt/presentation.xml"])
    prels = relationship_map(parts, "ppt/presentation.xml")
    size = pres.find(q(P, "sldSz"))
    width = int(size.get("cx"))/EMU if size is not None else None
    height = int(size.get("cy"))/EMU if size is not None else None
    layouts = {}
    masters = []
    for mid in pres.findall(".//" + q(P, "sldMasterId")):
        rid = mid.get(q(R, "id"))
        if rid not in prels:
            continue
        mpart = prels[rid]["part"]
        mroot = parse(parts[mpart])
        mrels = relationship_map(parts, mpart)
        mrec = {"part": mpart, "sha256": hashlib.sha256(parts[mpart]).hexdigest(), "layouts": []}
        for lid in mroot.findall(".//" + q(P, "sldLayoutId")):
            lrid = lid.get(q(R, "id"))
            if lrid not in mrels:
                continue
            lpart = mrels[lrid]["part"]
            lroot = parse(parts[lpart])
            csld = lroot.find(q(P, "cSld"))
            name = csld.get("name") if csld is not None else Path(lpart).stem
            placeholders = []
            for sp in lroot.findall(".//" + q(P, "sp")):
                rec = _shape_record(sp, lpart, parts)
                if rec and rec["placeholder"]:
                    placeholders.append(rec)
            layouts[lpart] = {"part": lpart, "name": name, "type": lroot.get("type"),
                              "id": lid.get("id"), "master_part": mpart,
                              "sha256": hashlib.sha256(parts[lpart]).hexdigest(),
                              "placeholders": placeholders}
            mrec["layouts"].append(lpart)
        masters.append(mrec)
    themes = []
    for name, data in parts.items():
        if name.startswith("ppt/theme/") and name.endswith(".xml"):
            root = parse(data)
            scheme = root.find(".//" + q(A, "clrScheme"))
            colors = {}
            if scheme is not None:
                for child in list(scheme):
                    c = list(child)[0] if list(child) else None
                    if c is not None:
                        colors[child.tag.rsplit("}", 1)[-1]] = c.get("val") or c.get("lastClr")
            major = root.find(".//" + q(A, "majorFont") + "/" + q(A, "latin"))
            minor = root.find(".//" + q(A, "minorFont") + "/" + q(A, "latin"))
            themes.append({"part": name, "name": root.get("name"),
                           "major_font": major.get("typeface") if major is not None else None,
                           "minor_font": minor.get("typeface") if minor is not None else None,
                           "colors": colors, "sha256": hashlib.sha256(data).hexdigest()})
    slides = []
    for index, sldid in enumerate(pres.findall(".//" + q(P, "sldId")), 1):
        rid = sldid.get(q(R, "id"))
        require(rid in prels, f"Slide {index} has unresolved relationship {rid}")
        spart = prels[rid]["part"]
        root = parse(parts[spart])
        srels = relationship_map(parts, spart)
        layout_part = next((v["part"] for v in srels.values() if v["type"] == RT + "/slideLayout"), None)
        shapes = []
        tree = root.find(".//" + q(P, "spTree"))
        if tree is not None:
            for node in list(tree):
                if node.tag not in {q(P, "sp"), q(P, "pic"), q(P, "graphicFrame"), q(P, "grpSp"), q(P, "cxnSp")}:
                    continue
                rec = _shape_record(node, spart, parts)
                if rec:
                    shapes.append(rec)
        notes_part = next((v["part"] for v in srels.values() if v["type"] == RT + "/notesSlide"), None)
        notes = None
        if notes_part and notes_part in parts:
            nr = parse(parts[notes_part])
            note_paras = []
            for sp in nr.findall(".//" + q(P, "sp")):
                ph = sp.find(".//" + q(P, "ph"))
                if ph is not None and ph.get("type", "body") == "body":
                    for para in sp.findall(".//" + q(A, "p")):
                        pieces = []
                        for child in para.iter():
                            if child.tag == q(A, "t") and child.text:
                                pieces.append(child.text)
                            elif child.tag == q(A, "br"):
                                pieces.append("\n")
                        note_paras.append("".join(pieces))
            notes = "\n".join(note_paras)
        framework = parse(parts[spart])
        ftree = framework.find(".//" + q(P, "spTree"))
        if ftree is not None:
            for node in list(ftree):
                if node.tag in {q(P, "sp"), q(P, "pic"), q(P, "graphicFrame"), q(P, "grpSp"), q(P, "cxnSp")}:
                    ftree.remove(node)
        slides.append({"slide": index, "part": spart, "id": sldid.get("id"),
                       "layout_part": layout_part,
                       "layout": layouts.get(layout_part, {}).get("name"),
                       "shapes": shapes, "notes_part": notes_part,
                       "notes": notes, "native_notes": bool(notes_part and notes and notes.strip()),
                       "xml_sha256": hashlib.sha256(parts[spart]).hexdigest(),
                       "canonical_xml_sha256": canonical_xml_hash(root),
                       "framework_sha256": canonical_xml_hash(framework)})
    return {"file": str(path), "sha256": sha256(path), "slide_count": len(slides),
            "slide_width_in": width, "slide_height_in": height,
            "masters": masters, "layouts": list(layouts.values()), "themes": themes,
            "slides": slides,
            "parts": {n: hashlib.sha256(d).hexdigest() for n, d in parts.items()},
            "semantic_parts": {n: semantic_part_hash(n, d) for n, d in parts.items()}}


def render_pptx(path: Path, output_dir: Path, dpi=110):
    """Render with real local programs; never report a preview without files."""
    path = Path(path)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    lo = shutil.which("libreoffice") or shutil.which("soffice")
    ppm = shutil.which("pdftoppm")
    require(lo, "LibreOffice/soffice unavailable; PPTX was not rendered")
    require(ppm, "pdftoppm unavailable; PDF-to-PNG preview was not rendered")
    commands = []
    with tempfile.TemporaryDirectory(prefix="lo-profile-") as profile:
        cmd = [lo, "--headless", f"-env:UserInstallation={Path(profile).as_uri()}",
               "--convert-to", "pdf", "--outdir", str(output_dir), str(path)]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=150)
        commands.append({"argv": cmd, "returncode": proc.returncode,
                         "stdout": proc.stdout[-2000:], "stderr": proc.stderr[-2000:]})
        require(proc.returncode == 0, f"LibreOffice failed: {proc.stderr or proc.stdout}")
    made_pdf = output_dir / (path.stem + ".pdf")
    require(made_pdf.is_file() and made_pdf.stat().st_size > 0,
            "LibreOffice returned success but did not create a nonempty PDF")
    pdf = output_dir / "preview.pdf"
    if made_pdf != pdf:
        if pdf.exists():
            pdf.unlink()
        made_pdf.replace(pdf)
    cmd = [ppm, "-png", "-r", str(dpi), str(pdf), str(output_dir / "slide")]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=150)
    commands.append({"argv": cmd, "returncode": proc.returncode,
                     "stdout": proc.stdout[-2000:], "stderr": proc.stderr[-2000:]})
    require(proc.returncode == 0, f"pdftoppm failed: {proc.stderr or proc.stdout}")
    pngs = sorted(output_dir.glob("slide-*.png"))
    require(pngs, "pdftoppm returned success but created no PNG pages")
    renamed = []
    for i, old in enumerate(pngs, 1):
        new = output_dir / f"slide-{i:03d}.png"
        if old != new:
            old.replace(new)
        renamed.append(new)
    # Verify every PNG and obtain dimensions.
    pages = []
    for png in renamed:
        data = png.read_bytes()
        wh = image_dimensions(data)
        require(wh[0] > 0 and wh[1] > 0, f"Invalid PNG render: {png}")
        pages.append({"file": png.name, "width": wh[0], "height": wh[1],
                      "sha256": sha256(png)})
    require(len(pages) == inspect_pptx(path)["slide_count"],
            f"Rendered page count {len(pages)} differs from PPTX slide count")
    return {"status": "rendered", "pdf": pdf.name, "pages": pages,
            "commands": commands, "visual_science_review": "not_performed_by_helper"}


def package_version():
    record = {"python": os.sys.version.split()[0], "ooxml_helper": 1,
              "random_seed": "not_applicable_no_stochastic_operation"}
    lo = shutil.which("libreoffice") or shutil.which("soffice")
    if lo:
        try:
            record["libreoffice"] = subprocess.run([lo, "--version"], capture_output=True,
                                                   text=True, timeout=10).stdout.strip()
        except Exception as exc:
            record["libreoffice_version_error"] = str(exc)
    return record
