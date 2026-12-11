"""تجهيز صور أمازون من صور المورد الحقيقية (من غير ما نخترع شكل للمنتج).

1) صورة أساسية: المنتج على خلفية بيضا 100% (شرط أمازون)
2) كارت مميزات بالعربي
3) كارت بانر باسم المنتج
4) صور المورد بمقاس مربع عالي الجودة
5) لقطة تفاصيل (زووم) لو الصور أقل من المطلوب
"""
from __future__ import annotations

import io
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps, features

ASSETS = Path(__file__).parent / "assets"
FONT_BOLD = str(ASSETS / "Cairo.ttf")   # خط Cairo: عربي + إنجليزي
_HAS_RAQM = features.check("raqm")

_rembg_session = None


def _ar(text: str) -> str:
    """لو Pillow مافيهوش raqm نشكّل الحروف العربي يدوي."""
    if _HAS_RAQM:
        return text
    import arabic_reshaper
    from bidi.algorithm import get_display
    return get_display(arabic_reshaper.reshape(text))


def _draw_ar(draw: ImageDraw.ImageDraw, xy, text, font, fill, anchor="ra"):
    kw = {"direction": "rtl", "language": "ar"} if _HAS_RAQM else {}
    draw.text(xy, _ar(text), font=font, fill=fill, anchor=anchor, **kw)


def _text_w(draw, text, font) -> float:
    kw = {"direction": "rtl", "language": "ar"} if _HAS_RAQM else {}
    l, _, r, _ = draw.textbbox((0, 0), _ar(text), font=font, **kw)
    return r - l


def load(img_bytes: bytes) -> Image.Image:
    return ImageOps.exif_transpose(Image.open(io.BytesIO(img_bytes))).convert("RGB")


def cutout(img: Image.Image) -> Image.Image:
    """يشيل الخلفية ويرجع المنتج RGBA مقصوص على حدوده."""
    global _rembg_session
    from rembg import new_session, remove
    if _rembg_session is None:
        _rembg_session = new_session("isnet-general-use")
    out = remove(img, session=_rembg_session, post_process_mask=True)
    alpha = out.getchannel("A")
    # نشيل البواقي الشفافة الضعيفة
    alpha = alpha.point(lambda a: 0 if a < 25 else a)
    out.putalpha(alpha)
    bbox = alpha.getbbox()
    return out.crop(bbox) if bbox else out


def _paste_center(canvas: Image.Image, obj: Image.Image, box, fill_ratio=0.85, shadow=True):
    x0, y0, x1, y1 = box
    bw, bh = x1 - x0, y1 - y0
    scale = min(bw * fill_ratio / obj.width, bh * fill_ratio / obj.height)
    obj = obj.resize((max(1, int(obj.width * scale)), max(1, int(obj.height * scale))), Image.LANCZOS)
    px = x0 + (bw - obj.width) // 2
    py = y0 + (bh - obj.height) // 2
    if shadow:
        sh = Image.new("RGBA", obj.size, (0, 0, 0, 0))
        sh.putalpha(obj.getchannel("A").point(lambda a: int(a * 0.25)))
        sh = sh.filter(ImageFilter.GaussianBlur(25))
        canvas.alpha_composite(sh, (px + 15, py + 25)) if canvas.mode == "RGBA" else canvas.paste(sh, (px + 15, py + 25), sh)
    if canvas.mode == "RGBA":
        canvas.alpha_composite(obj, (px, py))
    else:
        canvas.paste(obj, (px, py), obj)


def main_image(cut: Image.Image, size: int) -> Image.Image:
    """خلفية بيضا نقية RGB(255,255,255) والمنتج ~85% من الصورة — من غير ظل ولا كلام."""
    canvas = Image.new("RGB", (size, size), (255, 255, 255))
    _paste_center(canvas, cut, (0, 0, size, size), fill_ratio=0.85, shadow=False)
    return canvas


def features_card(cut: Image.Image, features_ar: list[str], title_ar: str, size: int, accent: str) -> Image.Image:
    canvas = Image.new("RGBA", (size, size), (250, 247, 242, 255))
    d = ImageDraw.Draw(canvas)
    # شريط علوي
    d.rectangle([0, 0, size, int(size * 0.13)], fill=accent)
    _fit_title = _shrink_to_fit(d, title_ar, FONT_BOLD, int(size * 0.05), size * 0.9)
    _draw_ar(d, (size // 2, int(size * 0.065)), title_ar, _fit_title, "white", anchor="mm")
    # المنتج على الشمال
    _paste_center(canvas, cut, (int(size * 0.02), int(size * 0.15), int(size * 0.52), size - int(size * 0.03)), 0.9)
    # المميزات على اليمين
    feats = [f for f in features_ar if f.strip()][:6]
    f_feat = _font(FONT_BOLD, int(size * 0.036))
    top = int(size * 0.2)
    step = int((size * 0.75) / max(len(feats), 1))
    right = int(size * 0.95)
    for i, feat in enumerate(feats):
        y = top + i * step + step // 2
        r = int(size * 0.022)
        d.ellipse([right - 2 * r, y - r, right, y + r], fill=accent)
        cx, cy = right - r, y
        d.line([(cx - r * 0.45, cy), (cx - r * 0.1, cy + r * 0.4), (cx + r * 0.5, cy - r * 0.4)], fill="white", width=max(3, r // 5))
        fnt = _shrink_to_fit(d, feat, FONT_BOLD, f_feat.size, size * 0.38)
        _draw_ar(d, (right - 3 * r, y), feat, fnt, (40, 40, 40), anchor="rm")
    return canvas.convert("RGB")


def banner_card(cut: Image.Image, name_ar: str, size: int, accent: str) -> Image.Image:
    # خلفية متدرجة ناعمة من لون البراند
    a = Image.new("RGB", (size, size), _hex(accent))
    b = Image.new("RGB", (size, size), (30, 30, 30))
    mask = Image.linear_gradient("L").resize((size, size))
    canvas = Image.composite(b, a, mask).convert("RGBA")
    _paste_center(canvas, cut, (0, int(size * 0.05), size, int(size * 0.8)), 0.85)
    d = ImageDraw.Draw(canvas)
    fnt = _shrink_to_fit(d, name_ar, FONT_BOLD, int(size * 0.06), size * 0.9)
    _draw_ar(d, (size // 2, int(size * 0.88)), name_ar, fnt, "white", anchor="mm")
    return canvas.convert("RGB")


def square_photo(img: Image.Image, size: int) -> Image.Image:
    """صورة المورد: قص مربع من النص + تحسين بسيط للإضاءة والحدة."""
    sq = ImageOps.fit(img, (size, size), Image.LANCZOS, centering=(0.5, 0.5))
    sq = ImageEnhance.Contrast(sq).enhance(1.05)
    sq = ImageEnhance.Sharpness(sq).enhance(1.2)
    return sq


def detail_crop(cut: Image.Image, size: int) -> Image.Image:
    """لقطة زووم على النص العلوي من المنتج على خلفية بيضا."""
    w, h = cut.size
    part = cut.crop((int(w * 0.1), 0, int(w * 0.9), int(h * 0.6)))
    canvas = Image.new("RGB", (size, size), (255, 255, 255))
    _paste_center(canvas, part, (0, 0, size, size), 0.95, shadow=False)
    return canvas


def build_set(photos: list[bytes], main_index: int, features_ar: list[str], name_ar: str,
              cfg: dict, skip_photos: set[int] | None = None,
              extra: list[tuple[str, bytes]] | None = None) -> list[tuple[str, bytes]]:
    """skip_photos: صور المورد اللي مش هتتحط (عليها علامة مائية). extra: صور Gemini النضيفة."""
    skip_photos = skip_photos or set()
    size = int(cfg.get("size", 2000))
    accent = cfg.get("accent_color", "#C8781E")
    imgs = [load(p) for p in photos]
    main_src = imgs[main_index] if 0 <= main_index < len(imgs) else imgs[0]
    cut = cutout(main_src)

    out: list[tuple[str, Image.Image]] = [("main", main_image(cut, size))]
    for name, data in extra or []:
        out.append((name, ImageOps.fit(load(data), (size, size), Image.LANCZOS)))
    out += [
        ("features", features_card(cut, features_ar, name_ar, size, accent)),
        ("banner", banner_card(cut, name_ar, size, accent)),
    ]
    for i, im in enumerate(imgs):
        if i not in skip_photos:
            out.append((f"photo{i + 1}", square_photo(im, size)))
    if len(out) < int(cfg.get("min_images", 5)):
        out.append(("detail", detail_crop(cut, size)))
    result = []
    for name, im in out[:9]:  # أمازون: صورة أساسية + 8 إضافية
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=92, optimize=True)
        result.append((name, buf.getvalue()))
    return result


def _font(path, size):
    f = ImageFont.truetype(path, size)
    try:
        f.set_variation_by_name("Bold")
    except Exception:  # noqa: BLE001  (خط مش variable)
        pass
    return f


def _shrink_to_fit(draw, text, font_path, start, max_w):
    s = start
    while s > 20:
        f = _font(font_path, s)
        if _text_w(draw, text, f) <= max_w:
            return f
        s -= 4
    return _font(font_path, s)


def _hex(h: str):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
