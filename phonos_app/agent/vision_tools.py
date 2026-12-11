"""Copilot tools for looking closely at images: figures from papers, micrographs, gels, plots, photographs.

The model sees an image only at the resolution the harness sends it (about 2 000 px on the long side, four
images per request).  These tools let it *work* on a picture: ask for a cropped, enlarged, contrast-stretched
view of the part that matters, a grid with pixel coordinates to say where something is, a side-by-side or
difference of two images, a contact sheet of many images in one request, text recognised from a scan, and the
numbers behind a published plot (``plot_digitize``).  Images come from the same sources as the PDF tools
(``doc_sources``) and are returned through the ``_images`` channel, which the harness hands to models that
take images.

Everything is read-only; ``save=true`` stores the result in the workspace.  Numbers read off a picture are
approximations, and the tools say so.
"""

from __future__ import annotations

import base64
import io
import math

from . import doc_sources, ocr
from .tools import ToolContext, ToolError, ToolSpec, _int, _schema, _text

MAX_PIXELS = 100_000_000
MAX_SIDE = 2400
NODE = "pack:docs.vision"
SOURCE = {"type": "string", "description": "Image: a workspace path, file:<id>, job:<id>/<name>, artifact:<uid> or a "
          "public image URL. For a PDF page use pdf_page_image (save=true), then pass its path."}
BOX = {"type": "array", "items": {"type": "number"},
       "description": "[x0, y0, x1, y1]: fractions of the image (all values ≤ 1) or pixels."}


def _pil():
    try:
        from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps
    except ImportError as exc:  # pragma: no cover - Pillow is a core dependency
        raise ToolError("Pillow is not installed on this server.", kind="unavailable") from exc
    return Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps


def load_image(ctx: ToolContext, source: str):
    Image, _d, _e, _f, _ft, ImageOps = _pil()
    loaded = doc_sources.load(ctx, source, accept="image/*,*/*;q=0.5")
    head = loaded.data[:200].lstrip().lower()
    if head.startswith((b"<svg", b"<?xml")) and b"<svg" in loaded.data[:2000].lower():
        raise ToolError("SVG is vector text, not a picture: read it with ws_read, or render it first.", kind="invalid_args")
    try:
        Image.MAX_IMAGE_PIXELS = MAX_PIXELS
        image = Image.open(io.BytesIO(loaded.data))
        if getattr(image, "n_frames", 1) > 1:
            image.seek(0)
        image.load()
        image = ImageOps.exif_transpose(image)
    except Exception as exc:  # noqa: BLE001 - Pillow raises many types
        raise ToolError(f"{loaded.name} could not be read as an image ({type(exc).__name__}: {str(exc)[:120]}).",
                        kind="invalid_args") from exc
    if image.width * image.height > MAX_PIXELS:
        raise ToolError(f"The image has {image.width * image.height / 1e6:.0f} megapixels; the limit is "
                        f"{MAX_PIXELS // 1_000_000}.", kind="invalid_args")
    return image, loaded


def _rgb(image):
    Image = _pil()[0]
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        base = Image.new("RGB", image.size, (255, 255, 255))
        base.paste(image.convert("RGBA"), mask=image.convert("RGBA").split()[-1])
        return base
    if image.mode in ("I;16", "I", "F"):
        import numpy as np

        arr = np.asarray(image, dtype=float)
        low, high = float(arr.min()), float(arr.max())
        scaled = ((arr - low) / (high - low or 1) * 255).astype("uint8")
        return Image.fromarray(scaled).convert("RGB")
    return image.convert("RGB")


def _png(image, max_side: int = 1600) -> dict:
    """An image as the harness wants it: ``{"media_type", "data"}``, shrunk to ``max_side`` and a sane byte size."""
    Image = _pil()[0]
    image = _rgb(image)
    scale = min(1.0, max_side / max(image.size))
    if scale < 1.0:
        image = image.resize((max(1, round(image.width * scale)), max(1, round(image.height * scale))), Image.LANCZOS)
    out = io.BytesIO()
    image.save(out, "PNG", optimize=True)
    media = "image/png"
    if out.tell() > 3_500_000:
        out = io.BytesIO()
        image.save(out, "JPEG", quality=88)
        media = "image/jpeg"
    return {"media_type": media, "data": base64.b64encode(out.getvalue()).decode("ascii")}


def _box(value, size: tuple[int, int], name: str = "crop") -> tuple[int, int, int, int]:
    if value in (None, "", []):
        return 0, 0, size[0], size[1]
    if isinstance(value, str):
        value = [float(v) for v in value.strip("[] ").replace(",", " ").split()]
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        raise ToolError(f"{name} must be [x0, y0, x1, y1].", kind="invalid_args")
    x0, y0, x1, y1 = (float(v) for v in value)
    if max(abs(x0), abs(y0), abs(x1), abs(y1)) <= 1.0:
        x0, x1, y0, y1 = x0 * size[0], x1 * size[0], y0 * size[1], y1 * size[1]
    left, right = sorted((max(0, min(size[0], round(x0))), max(0, min(size[0], round(x1)))))
    top, bottom = sorted((max(0, min(size[1], round(y0))), max(0, min(size[1], round(y1)))))
    if right - left < 2 or bottom - top < 2:
        raise ToolError(f"{name} is empty: the image is {size[0]}x{size[1]} px.", kind="invalid_args")
    return left, top, right, bottom


def _font(size: int):
    ImageFont = _pil()[4]
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # old Pillow
        return ImageFont.load_default()


def _save(ctx: ToolContext, loaded, image, suffix: str, tool: str, max_side: int = 2400) -> str:
    payload = _png(image, max_side)
    base = doc_sources.slug(loaded.name.rsplit(".", 1)[0], "image")
    ext = "jpg" if payload["media_type"] == "image/jpeg" else "png"
    return doc_sources.save_to_workspace(ctx, f"images/{base}_{suffix}.{ext}", base64.b64decode(payload["data"]), tool)


# ---------------------------------------------------------------------------
# image_info
# ---------------------------------------------------------------------------
def image_info(ctx: ToolContext, args: dict) -> dict:
    import numpy as np

    image, loaded = load_image(ctx, args.get("source"))
    Image = _pil()[0]
    info = {"ok": True, "name": loaded.name, "origin": loaded.origin, "format": image.format or None,
            "mode": image.mode, "width": image.width, "height": image.height,
            "megapixels": round(image.width * image.height / 1e6, 2), "bytes": len(loaded.data)}
    dpi = image.info.get("dpi")
    if dpi:
        info["dpi"] = [round(float(d)) for d in dpi][:2]
        info["size_inches"] = [round(image.width / dpi[0], 2), round(image.height / dpi[1], 2)] if dpi[0] and dpi[1] else None
    exif = {}
    try:
        raw = image.getexif()
        names = {271: "make", 272: "model", 305: "software", 306: "datetime", 274: "orientation"}
        exif = {names[k]: str(v)[:80] for k, v in raw.items() if k in names}
        if raw.get_ifd(0x8825):
            exif["gps"] = "location data present (not shown)"
    except Exception:  # noqa: BLE001
        pass
    if exif:
        info["exif"] = exif
    gray = np.asarray(_rgb(image).convert("L"), dtype=float)
    small = gray if max(gray.shape) <= 1200 else gray[::max(1, max(gray.shape) // 1200), ::max(1, max(gray.shape) // 1200)]
    lap = (-4 * small[1:-1, 1:-1] + small[:-2, 1:-1] + small[2:, 1:-1] + small[1:-1, :-2] + small[1:-1, 2:])
    info["brightness_mean"] = round(float(gray.mean()), 1)
    info["contrast_sd"] = round(float(gray.std()), 1)
    info["sharpness"] = round(float(lap.var()), 1)
    info["near_white_fraction"] = round(float((gray > 235).mean()), 3)
    info["near_black_fraction"] = round(float((gray < 20).mean()), 3)
    palette = _rgb(image).copy()
    palette.thumbnail((200, 200))
    colors = palette.quantize(colors=6, method=Image.Quantize.MEDIANCUT)
    counts = sorted(colors.getcolors() or [], reverse=True)[:6]
    pal = colors.getpalette() or []
    total = sum(c for c, _i in counts) or 1
    info["dominant_colors"] = [{"hex": "#%02x%02x%02x" % tuple(pal[i * 3:i * 3 + 3]), "share": round(c / total, 3)}
                               for c, i in counts]
    notes = []
    if info["sharpness"] < 15 and max(image.size) > 300:
        notes.append("Low sharpness: the image looks blurred or heavily compressed; small text and fine detail will not "
                     "be reliable.")
    if min(image.size) < 300:
        notes.append("Small image: details are limited by its resolution, zooming in will not add information.")
    if info["near_white_fraction"] > 0.6:
        notes.append("Mostly white: likely a plot, diagram, scan or document page.")
    if info["near_black_fraction"] > 0.6:
        notes.append("Mostly dark: likely a fluorescence image or blot; stretch the contrast with image_view contrast=2.")
    info["notes"] = notes
    info["summary"] = (f"{loaded.name}: {image.width}x{image.height} px {image.format or image.mode}"
                       + (f", {info['dpi'][0]} dpi" if dpi else "") + ".")
    info["hint"] = "Look at it with image_view (crop/zoom/contrast/grid), read text with image_text."
    return info


# ---------------------------------------------------------------------------
# image_view
# ---------------------------------------------------------------------------
def _grid(image, scale: float, origin: tuple[int, int], count: int):
    """Grid lines labelled with *original-image* pixel coordinates, so positions can be quoted back to tools."""
    Image, ImageDraw = _pil()[0], _pil()[1]
    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = _font(max(11, round(min(image.size) / 45)))
    for i in range(1, count):
        x = round(image.width * i / count)
        y = round(image.height * i / count)
        draw.line([(x, 0), (x, image.height)], fill=(255, 0, 200, 120), width=1)
        draw.line([(0, y), (image.width, y)], fill=(255, 0, 200, 120), width=1)
        draw.text((x + 2, 2), str(round(origin[0] + x / scale)), fill=(255, 0, 200, 255), font=font, stroke_width=2,
                  stroke_fill=(255, 255, 255, 255))
        draw.text((2, y + 2), str(round(origin[1] + y / scale)), fill=(255, 0, 200, 255), font=font, stroke_width=2,
                  stroke_fill=(255, 255, 255, 255))
    return Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB")


def image_view(ctx: ToolContext, args: dict) -> dict:
    Image, _draw, ImageEnhance, ImageFilter, _font_, ImageOps = _pil()
    image, loaded = load_image(ctx, args.get("source"))
    full = (image.width, image.height)
    left, top, right, bottom = _box(args.get("crop"), full)
    view = _rgb(image).crop((left, top, right, bottom))
    if args.get("rotate"):
        view = view.rotate(-float(args["rotate"]), expand=True, fillcolor=(255, 255, 255), resample=Image.BICUBIC)
    steps = []
    if args.get("grayscale"):
        view = view.convert("L").convert("RGB")
        steps.append("grayscale")
    if args.get("invert"):
        view = ImageOps.invert(view)
        steps.append("inverted")
    if args.get("autocontrast"):
        view = ImageOps.autocontrast(view, cutoff=1)
        steps.append("autocontrast")
    for key, enhancer in (("contrast", ImageEnhance.Contrast), ("brightness", ImageEnhance.Brightness),
                          ("sharpen", ImageEnhance.Sharpness)):
        value = args.get(key)
        if value not in (None, "") and float(value) != 1.0:
            view = enhancer(view).enhance(float(value))
            steps.append(f"{key} x{float(value):g}")
    if args.get("denoise"):
        view = view.filter(ImageFilter.MedianFilter(3))
        steps.append("median filter")
    max_side = max(400, min(_int(args.get("max_side"), default=1600) or 1600, MAX_SIDE))
    zoom = float(args.get("zoom") or 1.0)
    target = min(max_side, max(view.size) * max(0.1, min(zoom, 16.0)))
    scale = target / max(view.size)
    if abs(scale - 1.0) > 0.01:
        view = view.resize((max(1, round(view.width * scale)), max(1, round(view.height * scale))),
                           Image.LANCZOS if scale < 1 else Image.BICUBIC)
    if args.get("grid"):
        count = max(2, min(_int(args.get("grid"), default=10) or 10, 20))
        view = _grid(view, scale if not args.get("rotate") else 1.0, (left, top), count)
        steps.append(f"{count}x{count} grid (labels are pixel coordinates of the original {full[0]}x{full[1]} image)")
    out = {"ok": True, "name": loaded.name, "original_size": list(full), "region": [left, top, right, bottom],
           "shown_size": list(view.size), "magnification": round(scale, 2), "steps": steps,
           "summary": f"{loaded.name}: region ({left},{top})-({right},{bottom}) of {full[0]}x{full[1]}"
                      + (f", {', '.join(steps[:3])}" if steps else "") + f", shown at {view.width}x{view.height}.",
           "_images": [_png(view, max_side)]}
    if scale > 1.05 and (right - left) < 300:
        out["note"] = "Magnifying a small region adds no detail beyond the original pixels."
    if args.get("save"):
        path = _save(ctx, loaded, view, f"view_{left}_{top}_{right}_{bottom}", "image_view")
        if path:
            out["path"] = path
            out["files_changed"] = [path]
    return out


# ---------------------------------------------------------------------------
# image_text
# ---------------------------------------------------------------------------
def image_text(ctx: ToolContext, args: dict) -> dict:
    image, loaded = load_image(ctx, args.get("source"))
    if not ocr.engine():
        raise ToolError(ocr.missing_hint(), kind="unavailable")
    left, top, right, bottom = _box(args.get("crop"), (image.width, image.height))
    view = _rgb(image).crop((left, top, right, bottom))
    zoom = max(1.0, min(float(args.get("zoom") or (2.0 if max(view.size) < 1000 else 1.0)), 4.0))
    if zoom > 1.0:
        view = view.resize((round(view.width * zoom), round(view.height * zoom)), _pil()[0].LANCZOS)
    buffer = io.BytesIO()
    view.save(buffer, "PNG")
    try:
        lines = ocr.read(buffer.getvalue(), _text(args.get("lang"), 12) or "eng")
    except RuntimeError as exc:
        raise ToolError(str(exc), kind="unavailable") from exc
    for line in lines:
        line["box"] = [left + round(v / zoom) if i % 2 == 0 else top + round(v / zoom) for i, v in enumerate(line["box"])]
    low = [ln for ln in lines if ln["confidence"] < 0.6]
    return {"ok": True, "name": loaded.name, "engine": ocr.engine(), "text": "\n".join(ln["text"] for ln in lines),
            "lines": lines[:300], "low_confidence_lines": len(low),
            "summary": f"{len(lines)} line(s) of text recognised in {loaded.name}"
                       + (f"; {len(low)} with low confidence" if low else "") + ".",
            "note": "OCR makes mistakes with numbers, Greek letters, sub/superscripts and chemical formulas: check them in "
                    "the picture (image_view) before relying on them."}


# ---------------------------------------------------------------------------
# image_compare
# ---------------------------------------------------------------------------
def image_compare(ctx: ToolContext, args: dict) -> dict:
    import numpy as np

    Image, ImageDraw = _pil()[0], _pil()[1]
    a, la = load_image(ctx, args.get("a"))
    b, lb = load_image(ctx, args.get("b"))
    a, b = _rgb(a), _rgb(b)
    resized = b.size != a.size
    if resized:
        b = b.resize(a.size, Image.LANCZOS)
    mode = str(args.get("mode") or "diff")
    threshold = max(1, min(_int(args.get("threshold"), default=30) or 30, 255))
    x, y = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
    delta = np.abs(x - y).max(axis=2)
    changed = delta > threshold
    gx, gy = x.mean(axis=2), y.mean(axis=2)
    c1, c2 = (0.01 * 255) ** 2, (0.03 * 255) ** 2
    ssim = float(((2 * gx.mean() * gy.mean() + c1) * (2 * np.mean((gx - gx.mean()) * (gy - gy.mean())) + c2))
                 / ((gx.mean() ** 2 + gy.mean() ** 2 + c1) * (gx.var() + gy.var() + c2)))
    out = {"ok": True, "a": la.name, "b": lb.name, "size": list(a.size), "b_resized_to_a": resized,
           "changed_percent": round(float(changed.mean()) * 100, 2), "rmse": round(float(np.sqrt(((x - y) ** 2).mean())), 2),
           "global_ssim": round(ssim, 4), "threshold": threshold}
    if changed.any():
        ys, xs = np.nonzero(changed)
        out["changed_bbox"] = [int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())]
    if mode == "side_by_side":
        canvas = Image.new("RGB", (a.width * 2 + 10, a.height), (255, 255, 255))
        canvas.paste(a, (0, 0))
        canvas.paste(b, (a.width + 10, 0))
        picture = canvas
    elif mode == "blend":
        picture = Image.blend(a, b, 0.5)
    else:
        heat = np.clip(delta * 2, 0, 255).astype("uint8")
        base = np.asarray(a.convert("L").convert("RGB"), dtype=float) * 0.5 + 127
        mask = (heat > threshold)[..., None]
        marked = np.where(mask, np.stack([heat, np.zeros_like(heat), 255 - heat], axis=2), base).astype("uint8")
        picture = Image.fromarray(marked)
    out["_images"] = [_png(picture, 1800)]
    out["summary"] = (f"{out['changed_percent']}% of pixels differ by more than {threshold}/255 (global SSIM "
                      f"{out['global_ssim']}); view: {mode}.")
    out["note"] = ("Differences of lighting, compression or alignment also show up. This is a pixel comparison, not an "
                   "analysis of what changed.")
    return out


# ---------------------------------------------------------------------------
# image_montage
# ---------------------------------------------------------------------------
def image_montage(ctx: ToolContext, args: dict) -> dict:
    Image, ImageDraw = _pil()[0], _pil()[1]
    sources = args.get("sources")
    if isinstance(sources, str):
        sources = [s.strip() for s in sources.splitlines() if s.strip()]
    if not isinstance(sources, list) or not sources:
        raise ToolError("Pass sources: a list of 1-16 images.", kind="invalid_args")
    sources = sources[:16]
    tile = max(160, min(_int(args.get("tile"), default=480) or 480, 900))
    columns = max(1, min(_int(args.get("columns"), default=min(4, math.ceil(math.sqrt(len(sources))))) or 2, 8))
    labels = args.get("labels", True) is not False
    rows = math.ceil(len(sources) / columns)
    pad, band = 8, (28 if labels else 0)
    sheet = Image.new("RGB", (columns * (tile + pad) + pad, rows * (tile + band + pad) + pad), (255, 255, 255))
    draw = ImageDraw.Draw(sheet)
    font = _font(15)
    shown, failed = [], []
    for index, source in enumerate(sources):
        col, row = index % columns, index // columns
        x, y = pad + col * (tile + pad), pad + row * (tile + band + pad)
        try:
            image, loaded = load_image(ctx, source)
        except ToolError as exc:
            failed.append({"index": index, "source": str(source)[:80], "error": str(exc)[:120]})
            draw.rectangle([x, y, x + tile, y + tile + band], outline=(200, 0, 0))
            draw.text((x + 6, y + 6), f"#{index}: unavailable", fill=(200, 0, 0), font=font)
            continue
        thumb = _rgb(image)
        thumb.thumbnail((tile, tile))
        sheet.paste(thumb, (x + (tile - thumb.width) // 2, y + band + (tile - thumb.height) // 2))
        if labels:
            draw.text((x + 2, y + 4), f"#{index} {loaded.name}"[:44], fill=(20, 20, 20), font=font)
        shown.append({"index": index, "name": loaded.name, "size": [image.width, image.height]})
    return {"ok": bool(shown), "images": shown, "failed": failed, "columns": columns, "tile_px": tile,
            "summary": f"Contact sheet of {len(shown)} image(s), {columns} per row, each shrunk to fit {tile}px.",
            "_images": [_png(sheet, 2200)],
            "note": "Tiles are shrunk: look at the interesting one in full with image_view."}


# ---------------------------------------------------------------------------
# plot_digitize
# ---------------------------------------------------------------------------
def _axis(spec, name: str) -> dict:
    if not isinstance(spec, dict):
        raise ToolError(f"{name} must be {{\"pixels\": [p1, p2], \"values\": [v1, v2], \"log\": false}}: two reference "
                        "positions on that axis in image pixels (read them from image_view with grid) and the values "
                        "printed there.", kind="invalid_args")
    pixels, values = spec.get("pixels"), spec.get("values")
    try:
        p1, p2 = float(pixels[0]), float(pixels[1])
        v1, v2 = float(values[0]), float(values[1])
    except (TypeError, ValueError, IndexError) as exc:
        raise ToolError(f"{name}: give pixels [p1, p2] and values [v1, v2] as numbers.", kind="invalid_args") from exc
    if p1 == p2 or v1 == v2:
        raise ToolError(f"{name}: the two reference positions (and values) must differ.", kind="invalid_args")
    log = bool(spec.get("log"))
    if log and (v1 <= 0 or v2 <= 0):
        raise ToolError(f"{name}: a log axis needs positive reference values.", kind="invalid_args")
    return {"p1": p1, "p2": p2, "v1": math.log10(v1) if log else v1, "v2": math.log10(v2) if log else v2, "log": log}


def _to_value(axis: dict, pixel: float) -> float:
    value = axis["v1"] + (pixel - axis["p1"]) * (axis["v2"] - axis["v1"]) / (axis["p2"] - axis["p1"])
    return 10 ** value if axis["log"] else value


def plot_digitize(ctx: ToolContext, args: dict) -> dict:
    import numpy as np

    Image, ImageDraw = _pil()[0], _pil()[1]
    image, loaded = load_image(ctx, args.get("source"))
    rgb = _rgb(image)
    x_axis, y_axis = _axis(args.get("x_axis"), "x_axis"), _axis(args.get("y_axis"), "y_axis")
    results: list[dict] = []
    drawn: list[tuple[float, float]] = []
    if args.get("points"):
        for item in args["points"][:500]:
            try:
                px, py = float(item[0]), float(item[1])
            except (TypeError, ValueError, IndexError) as exc:
                raise ToolError("points must be [[px, py], …] in image pixels.", kind="invalid_args") from exc
            results.append({"x": _sig(_to_value(x_axis, px)), "y": _sig(_to_value(y_axis, py)), "pixel": [px, py]})
            drawn.append((px, py))
        mode = "points"
    elif args.get("color"):
        try:
            target = _pil()[0].new("RGB", (1, 1), args["color"]).getpixel((0, 0))
        except ValueError as exc:
            raise ToolError(f"Unknown colour {args['color']!r}: use #rrggbb or a name such as red.", kind="invalid_args") from exc
        left, top, right, bottom = _box(args.get("area"), rgb.size, "area")
        arr = np.asarray(rgb, dtype=float)[top:bottom, left:right]
        distance = np.sqrt(((arr - np.array(target, dtype=float)) ** 2).sum(axis=2))
        mask = distance <= float(args.get("tolerance") or 60)
        if mask.sum() < 3:
            raise ToolError(f"Almost no pixels of colour {args['color']} (±{args.get('tolerance') or 60}) in the area "
                            f"({left},{top})-({right},{bottom}). Check the colour with image_view, or raise tolerance.",
                            kind="not_found")
        kind = str(args.get("kind") or "line")
        if kind == "markers":
            from scipy import ndimage

            labelled, count = ndimage.label(mask)
            minimum = max(4, int(args.get("min_pixels") or 12))
            for index in range(1, count + 1):
                ys, xs = np.nonzero(labelled == index)
                if len(xs) < minimum:
                    continue
                px, py = left + xs.mean(), top + ys.mean()
                results.append({"x": _sig(_to_value(x_axis, px)), "y": _sig(_to_value(y_axis, py)),
                                "pixel": [round(float(px), 1), round(float(py), 1)], "size_px": int(len(xs))})
                drawn.append((px, py))
            results.sort(key=lambda r: r["pixel"][0])
            mode = "markers"
        else:
            columns = np.nonzero(mask.any(axis=0))[0]
            count = max(5, min(_int(args.get("n"), default=40) or 40, 400))
            picks = np.unique(np.linspace(columns.min(), columns.max(), count).round().astype(int))
            for column in picks:
                near = columns[(columns >= column - 1) & (columns <= column + 1)]
                if not len(near):
                    continue
                ys = np.nonzero(mask[:, near].any(axis=1))[0]
                px, py = left + float(column), top + float(np.median(ys))
                results.append({"x": _sig(_to_value(x_axis, px)), "y": _sig(_to_value(y_axis, py)),
                                "pixel": [round(px, 1), round(py, 1)]})
                drawn.append((px, py))
            mode = "line"
    else:
        raise ToolError("Give points ([[px, py], …] you read off the image) or color (trace a series by its colour).",
                        kind="invalid_args")
    if not results:
        raise ToolError("Nothing was found to digitise.", kind="not_found")
    check = rgb.copy()
    draw = ImageDraw.Draw(check)
    radius = max(3, round(max(check.size) / 220))
    for px, py in drawn[:600]:
        draw.ellipse([px - radius, py - radius, px + radius, py + radius], outline=(255, 0, 200), width=2)
    res_x = abs(x_axis["v2"] - x_axis["v1"]) / abs(x_axis["p2"] - x_axis["p1"])
    res_y = abs(y_axis["v2"] - y_axis["v1"]) / abs(y_axis["p2"] - y_axis["p1"])
    out = {"ok": True, "name": loaded.name, "mode": mode, "points": results[:600],
           "resolution_per_pixel": {"x": _sig(res_x) if not x_axis["log"] else "log axis (decades per pixel "
                                    f"{_sig(res_x)})", "y": _sig(res_y) if not y_axis["log"] else
                                    f"log axis (decades per pixel {_sig(res_y)})"},
           "summary": f"{len(results)} point(s) read from {loaded.name} ({mode}).",
           "_images": [_png(check, 1800)],
           "note": "Values are read from a picture and are approximate (about ±1-2 pixels, i.e. the resolution above). "
                   "Say so when you report them, and check that the circles in the returned image sit on the data."}
    if args.get("save"):
        import csv

        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["x", "y"])
        writer.writerows([[r["x"], r["y"]] for r in results])
        path = doc_sources.save_to_workspace(
            ctx, f"data/{doc_sources.slug(loaded.name.rsplit('.', 1)[0])}_digitized.csv", buffer.getvalue().encode("utf-8"),
            "plot_digitize")
        if path:
            out["csv_path"] = path
            out["files_changed"] = [path]
    return out


def _sig(value: float, digits: int = 4):
    if value == 0 or not math.isfinite(value):
        return 0.0 if value == 0 else None
    return float(f"{value:.{digits}g}")


# ---------------------------------------------------------------------------
# specs
# ---------------------------------------------------------------------------
VISION_SPECS = [
    ToolSpec("image_info",
             "Facts about an image: size, format, DPI, camera/date metadata (location only flagged), brightness, "
             "contrast, sharpness, dominant colours, and notes on what that means for reading it. Use before "
             "trusting small details.",
             _schema({"source": SOURCE}, ["source"]), image_info, "Vision", tags=(NODE,), parallel=True),
    ToolSpec("image_view",
             "Look at an image your way: crop to a region, enlarge it, stretch contrast, sharpen, invert, grayscale, "
             "rotate, and overlay a labelled grid (grid=10 prints pixel coordinates of the ORIGINAL image on the "
             "lines, so you can say where something is and pass those numbers to plot_digitize or crop). The "
             "returned picture is attached for you to look at. Typical use: a figure from pdf_page_image, a "
             "western blot (autocontrast, zoom into one lane), a micrograph.",
             _schema({"source": SOURCE, "crop": BOX, "zoom": {"type": "number"}, "rotate": {"type": "number", "description": "Degrees clockwise."},
                      "contrast": {"type": "number"}, "brightness": {"type": "number"}, "sharpen": {"type": "number"},
                      "autocontrast": {"type": "boolean"}, "grayscale": {"type": "boolean"}, "invert": {"type": "boolean"},
                      "denoise": {"type": "boolean"}, "grid": {"type": "integer", "description": "Lines per side (2-20)."},
                      "max_side": {"type": "integer"}, "save": {"type": "boolean"}}, ["source"]),
             image_view, "Vision", tags=(NODE,), parallel=True),
    ToolSpec("image_text",
             "Recognise the text in an image or a region of it (OCR; needs an OCR engine on the server, otherwise "
             "look at the image yourself). Returns lines with pixel boxes and confidence.",
             _schema({"source": SOURCE, "crop": BOX, "zoom": {"type": "number"}, "lang": {"type": "string"}}, ["source"]),
             image_text, "Vision", tags=(NODE,), parallel=True),
    ToolSpec("image_compare",
             "Compare two images: % of pixels that differ, RMSE, global SSIM, where the change is (bounding box), "
             "and a picture (mode=diff heat map, side_by_side or blend). For before/after, replicate gels, or two "
             "renderings of the same figure. The second image is resized to the first.",
             _schema({"a": SOURCE, "b": SOURCE, "mode": {"type": "string", "enum": ["diff", "side_by_side", "blend"]},
                      "threshold": {"type": "integer"}}, ["a", "b"]),
             image_compare, "Vision", tags=(NODE,), parallel=True),
    ToolSpec("image_montage",
             "Put up to 16 images on one contact sheet with labels, so a whole set (all figures of a paper, replicate "
             "plots, a time series) reaches you in one image instead of sixteen. Tiles are shrunk; zoom into one "
             "afterwards with image_view.",
             _schema({"sources": {"type": "array", "items": {"type": "string"}}, "columns": {"type": "integer"},
                      "tile": {"type": "integer"}, "labels": {"type": "boolean"}}, ["sources"]),
             image_montage, "Vision", tags=(NODE,), parallel=True),
    ToolSpec("plot_digitize",
             "Read numbers off a plot image (a published figure). Calibrate each axis with two reference positions "
             "(pixel coordinates from image_view grid=… and the values printed there; log=true for log axes), then "
             "either pass points=[[px,py],…] you identified, or trace a series by its colour: color='#d62728', "
             "kind=line (a sample every column) or markers (centres of dots). Returns data coordinates, the "
             "resolution per pixel and a check image with the points circled. save=true writes a CSV.",
             _schema({"source": SOURCE,
                      "x_axis": {"type": "object", "description": "{pixels:[p1,p2], values:[v1,v2], log:false}"},
                      "y_axis": {"type": "object", "description": "{pixels:[p1,p2], values:[v1,v2], log:false}"},
                      "points": {"type": "array", "items": {"type": "array", "items": {"type": "number"}}},
                      "color": {"type": "string"}, "tolerance": {"type": "number"},
                      "kind": {"type": "string", "enum": ["line", "markers"]}, "area": BOX,
                      "n": {"type": "integer"}, "min_pixels": {"type": "integer"}, "save": {"type": "boolean"}},
                     ["source", "x_axis", "y_axis"]),
             plot_digitize, "Vision", tags=(NODE,)),
]
