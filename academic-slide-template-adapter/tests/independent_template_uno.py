#!/usr/bin/python3
"""Independent real-template producer using LibreOffice UNO (not pptx_ooxml).

Run with the system Python that provides uno. The generated PPTX is a test
fixture only; it is written to the caller's validation directory.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

import uno
from com.sun.star.awt import Point, Size
from com.sun.star.beans import PropertyValue


def prop(name, value):
    item = PropertyValue()
    item.Name, item.Value = name, value
    return item


def main():
    output = Path(sys.argv[1]).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        raise SystemExit(f"Refusing to overwrite fixture: {output}")
    pipe = "adapter_" + uuid.uuid4().hex
    with tempfile.TemporaryDirectory(prefix="adapter-independent-lo-") as profile:
        process = subprocess.Popen([
            "libreoffice", "--headless", "--nologo", "--nodefault", "--nofirststartwizard",
            f"-env:UserInstallation={Path(profile).as_uri()}",
            f"--accept=pipe,name={pipe};urp;StarOffice.ServiceManager"
        ], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            local = uno.getComponentContext()
            resolver = local.ServiceManager.createInstanceWithContext("com.sun.star.bridge.UnoUrlResolver", local)
            context = None
            for _ in range(100):
                try:
                    context = resolver.resolve(f"uno:pipe,name={pipe};urp;StarOffice.ComponentContext")
                    break
                except Exception:
                    if process.poll() is not None:
                        raise RuntimeError("LibreOffice listener exited")
                    time.sleep(0.1)
            if context is None:
                raise RuntimeError("LibreOffice UNO listener did not become ready")
            desktop = context.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", context)
            document = desktop.loadComponentFromURL("private:factory/simpress", "_blank", 0, (prop("Hidden", True),))
            page = document.DrawPages.getByIndex(0)
            # A genuine 4:3 template, unlike the 16:9 source fixture.
            page.Width, page.Height = 25400, 19050
            master = document.MasterPages.getByIndex(0)
            master.Width, master.Height = 25400, 19050
            page.Layout = 1
            shape = document.createInstance("com.sun.star.drawing.TextShape")
            shape.Position, shape.Size = Point(1400, 1100), Size(22000, 2600)
            page.add(shape)
            shape.String = "INDEPENDENT TEMPLATE EXEMPLAR — MUST NOT BE AN OUTPUT SLIDE"
            shape.CharFontName, shape.CharHeight, shape.CharColor = "Liberation Serif", 30.0, 0x7B1E3B
            # Materialize a real notes master in the exported template.
            notes_page = page.getNotesPage()
            note = document.createInstance("com.sun.star.drawing.TextShape")
            note.Position, note.Size = Point(1400, 15000), Size(18000, 1500)
            notes_page.add(note)
            note.String = "Template notes-master fixture"
            document.storeAsURL(output.as_uri(), (prop("FilterName", "Impress MS PowerPoint 2007 XML"),
                                                   prop("Overwrite", False)))
            document.close(True)
            desktop.terminate()
        finally:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.terminate()
                process.wait(timeout=10)
    if not output.is_file() or output.stat().st_size == 0:
        raise RuntimeError("LibreOffice did not produce the independent PPTX template")
    print(json.dumps({"template": str(output), "sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
                      "producer": "LibreOffice UNO independent of pptx_ooxml"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
