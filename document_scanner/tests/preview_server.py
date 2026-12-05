"""Local UI verification with generated pages; never talks to HA or a scanner."""
import asyncio
import io
import sys
import tempfile
from pathlib import Path

from aiohttp import web
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from run import build_app


class PreviewScanner:
    def __init__(self, settings):
        pass

    async def scan_page(self):
        image = Image.new("RGB", (900, 1273), "white")
        draw = ImageDraw.Draw(image)
        draw.text((70, 90), "MUSTERDOKUMENT - NUR ZUM TESTEN", fill="black", font_size=32)
        draw.text((70, 170), "2026-12-03 Beispielverein", fill="black", font_size=28)
        draw.text((70, 230), "Dies ist ein synthetischer Test ohne echte Daten.", fill="black", font_size=22)
        output = io.BytesIO()
        image.save(output, format="JPEG")
        image.close()
        await asyncio.sleep(0.1)
        return output.getvalue()


async def ai(text, settings):
    return {"date": "2026-12-03", "sender": "Beispielverein", "type": "Mitteilung", "subject": "Muster"}


async def ocr(job_id):
    return "Synthetisches Musterdokument vom 2026-12-03. Keine echten Daten."


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="document-scan-preview-") as temporary:
        temporary = str(Path(temporary).resolve())
        app = build_app(settings={"data_dir": str(Path(temporary) / "data"),
                                  "archive_dir": str(Path(temporary) / "archive"),
                                  "scan_enabled": True, "min_free_mb": 0},
                        scanner_factory=PreviewScanner, ai=ai, allow_test_loopback=True)
        app["state"].ocr = ocr
        web.run_app(app, host="127.0.0.1", port=18099, access_log=None)
