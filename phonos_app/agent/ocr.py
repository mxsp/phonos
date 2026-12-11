"""Optional text recognition for images and scanned PDF pages.

Phonos does not ship an OCR engine: if one of these is installed on the server it is used, otherwise the
tools say so and fall back to what a vision model can read itself.

* ``rapidocr_onnxruntime`` (pure Python wheels, no system packages; ``pip install rapidocr-onnxruntime``)
* ``pytesseract`` with the ``tesseract`` program on the PATH
"""

from __future__ import annotations

import importlib.util
import io
import shutil


def engine() -> str:
    """``"rapidocr"``, ``"tesseract"`` or ``""`` when nothing is installed."""
    if importlib.util.find_spec("rapidocr_onnxruntime") is not None:
        return "rapidocr"
    if importlib.util.find_spec("pytesseract") is not None and shutil.which("tesseract"):
        return "tesseract"
    return ""


def missing_hint() -> str:
    return ("No OCR engine is installed on this server (an administrator can add rapidocr-onnxruntime, or "
            "pytesseract with the tesseract program). A model that takes images can read the picture itself: use "
            "image_view or pdf_page_image and look at it.")


def read(png: bytes, lang: str = "eng") -> list[dict]:
    """``[{"text", "confidence", "box": [x0, y0, x1, y1]}]`` lines of text found in an image; raises RuntimeError."""
    name = engine()
    if not name:
        raise RuntimeError(missing_hint())
    from PIL import Image

    image = Image.open(io.BytesIO(png)).convert("RGB")
    lines: list[dict] = []
    if name == "rapidocr":
        import numpy as np
        from rapidocr_onnxruntime import RapidOCR

        found, _elapsed = RapidOCR()(np.asarray(image))
        for box, text, score in found or []:
            xs, ys = [p[0] for p in box], [p[1] for p in box]
            lines.append({"text": str(text), "confidence": round(float(score), 3),
                          "box": [round(min(xs)), round(min(ys)), round(max(xs)), round(max(ys))]})
    else:
        import pytesseract

        data = pytesseract.image_to_data(image, lang=lang, output_type=pytesseract.Output.DICT)
        grouped: dict[tuple, list[int]] = {}
        for i, word in enumerate(data["text"]):
            if str(word).strip() and float(data["conf"][i]) >= 0:
                grouped.setdefault((data["block_num"][i], data["par_num"][i], data["line_num"][i]), []).append(i)
        for indexes in grouped.values():
            lines.append({
                "text": " ".join(data["text"][i] for i in indexes),
                "confidence": round(sum(float(data["conf"][i]) for i in indexes) / len(indexes) / 100, 3),
                "box": [min(data["left"][i] for i in indexes), min(data["top"][i] for i in indexes),
                        max(data["left"][i] + data["width"][i] for i in indexes),
                        max(data["top"][i] + data["height"][i] for i in indexes)]})
    lines.sort(key=lambda item: (round(item["box"][1] / 12), item["box"][0]))
    return lines
