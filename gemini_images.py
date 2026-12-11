"""صور جديدة نضيفة للمنتج بـ Gemini، معمولة من صورة المنتج الحقيقية كمرجع.

بدل ما نستخدم صور المورد اللي عليها علامات مائية، Gemini يعمل لقطات جديدة
(استوديو + استخدام حقيقي) لنفس المنتج. وبعدها Claude يراجع كل صورة:
هل هي نفس المنتج بالظبط؟ وهل فيها أي كلام أو علامة مائية؟ أي صورة تفشل في المراجعة بتتشال.
"""
from __future__ import annotations

import base64
import io
import json
import os

import anthropic
from PIL import Image

BASE_RULES = (
    "Use the product in the reference photo EXACTLY as it is: same shape, proportions, colors, materials, "
    "knobs, buttons, grille pattern and details. Do not add, remove or redesign any part of the product. "
    "Photorealistic professional e-commerce photography, sharp focus, natural soft lighting. "
    "No text, no letters, no logos, no watermarks, no labels, no people, no hands, no other products. "
    "Square 1:1 image, product fully visible and centered."
)

DEFAULT_SCENES = [
    ("studio", "Clean studio product shot on a seamless light neutral background, 3/4 front angle, soft shadow."),
    ("living", "Lifestyle shot: the product placed on a wooden side table in a warm, elegant living room, softly blurred background."),
    ("desk", "Lifestyle shot: the product on a tidy office desk or reception counter, modern interior, softly blurred background."),
    ("closeup", "Close-up detail shot of the front of the product showing its materials and controls, shallow depth of field."),
]


def _to_jpeg(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=92)
    return buf.getvalue()


def generate_scenes(reference: bytes, product_desc: str, cfg: dict) -> list[tuple[str, bytes]]:
    """بيرجع [(اسم المشهد, JPEG bytes)] — المشاهد اللي فشلت بتتساب."""
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    ref_img = Image.open(io.BytesIO(reference)).convert("RGB")
    scenes = cfg.get("scenes") or DEFAULT_SCENES
    out = []
    for name, scene in scenes[: int(cfg.get("count", 3))]:
        prompt = f"Reference photo shows: {product_desc}.\n{scene}\n{BASE_RULES}"
        try:
            resp = client.models.generate_content(
                model=cfg.get("model", "gemini-2.5-flash-image"),
                contents=[prompt, ref_img],
                config=types.GenerateContentConfig(
                    response_modalities=["IMAGE"],
                    image_config=types.ImageConfig(aspect_ratio="1:1"),
                ),
            )
            for part in resp.candidates[0].content.parts:
                if part.inline_data and part.inline_data.data:
                    img = Image.open(io.BytesIO(part.inline_data.data))
                    out.append((f"ai-{name}", _to_jpeg(img)))
                    break
        except Exception as e:  # noqa: BLE001
            print(f"gemini scene {name} failed: {e}")
    return out


VERIFY_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["same_product", "has_text_or_watermark", "problems"],
    "properties": {
        "same_product": {"type": "boolean"},
        "has_text_or_watermark": {"type": "boolean"},
        "problems": {"type": "string"},
    },
}


VERIFY_PROMPT = (
    "Image A is the real product. Image B is an AI-generated listing photo. "
    "Is the product in B the same product as A, with no meaningful changes in shape, color, parts, "
    "controls or features that could mislead a buyer? Background/scene changes are fine. "
    "Also: does B contain any visible text, letters, logo or watermark? "
    "List problems briefly in Arabic (empty string if none)."
)


def verify(reference: bytes, generated: bytes, ai_cfg: dict) -> tuple[bool, str]:
    """مراجعة الصورة المتولدة مقابل الأصلية — عشان العميل يستلم نفس اللي شافه."""
    if ai_cfg.get("provider", "gemini") == "gemini":
        from google import genai
        from google.genai import types
        client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
        resp = client.models.generate_content(
            model=ai_cfg.get("gemini_model", "gemini-2.5-flash"),
            contents=["Image A:", types.Part.from_bytes(data=reference, mime_type="image/jpeg"),
                      "Image B:", types.Part.from_bytes(data=generated, mime_type="image/jpeg"), VERIFY_PROMPT],
            config=types.GenerateContentConfig(response_mime_type="application/json",
                                               response_json_schema=VERIFY_SCHEMA, temperature=0),
        )
        data = json.loads(resp.text)
        return data["same_product"] and not data["has_text_or_watermark"], data["problems"]
    return _verify_claude(reference, generated, ai_cfg)


def _verify_claude(reference: bytes, generated: bytes, ai_cfg: dict) -> tuple[bool, str]:
    client = anthropic.Anthropic()

    def img(b):
        return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                            "data": base64.standard_b64encode(b).decode()}}
    resp = client.beta.messages.create(
        model=ai_cfg.get("claude_model", "claude-opus-5-5"),
        max_tokens=4000,
        messages=[{"role": "user", "content": [
            {"type": "text", "text": "Image A (real product):"}, img(reference),
            {"type": "text", "text": "Image B (AI-generated listing photo):"}, img(generated),
            {"type": "text", "text": (
                "Is the product in B the same product as A, with no meaningful changes in shape, color, parts, "
                "controls or features that could mislead a buyer? Background/scene changes are fine. "
                "Also: does B contain any visible text, letters, logo or watermark? "
                "List problems briefly in Arabic (empty string if none).")},
        ]}],
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": VERIFY_SCHEMA}},
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    if resp.stop_reason != "end_turn":
        return False, "المراجعة ماكملتش"
    data = json.loads("".join(b.text for b in resp.content if b.type == "text"))
    ok = data["same_product"] and not data["has_text_or_watermark"]
    return ok, data["problems"]


def clean_images(reference: bytes, product_desc: str, gem_cfg: dict, ai_cfg: dict) -> tuple[list[tuple[str, bytes]], list[str]]:
    """يولّد ويراجع. بيرجع (الصور اللي عدّت، ملاحظات عن اللي اتشالت)."""
    kept, notes = [], []
    for name, data in generate_scenes(reference, product_desc, gem_cfg):
        try:
            ok, why = verify(reference, data, ai_cfg)
        except Exception as e:  # noqa: BLE001
            ok, why = False, f"تعذرت المراجعة: {e}"
        if ok:
            kept.append((name, data))
        else:
            notes.append(f"صورة Gemini «{name}» اتشالت: {why}")
    return kept, notes
