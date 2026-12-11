"""يقرا بوست المورد (نص + صور) بـ Claude ويطلع منه بيانات المنتج والليستنج كامل."""
from __future__ import annotations

import base64
import json
from typing import Literal

import anthropic
from pydantic import BaseModel, Field

CATEGORIES = ["electronics", "home", "kitchen", "toys", "beauty", "fashion", "other"]


class ImageNote(BaseModel):
    index: int
    has_watermark: bool
    has_text_overlay: bool
    good_for_main_image: bool


class Listing(BaseModel):
    cost_egp: float | None = Field(description="سعر المورد بالجنيه، null لو مش مكتوب")
    cost_source_text: str
    cost_confidence: Literal["high", "medium", "low"]
    product_name_ar: str
    category: Literal["electronics", "home", "kitchen", "toys", "beauty", "fashion", "other"]
    amazon_product_type: str
    title_en: str
    title_ar: str
    bullets_en: list[str]
    bullets_ar: list[str]
    description_en: str
    description_ar: str
    search_terms_en: str
    search_terms_ar: str
    infographic_features_ar: list[str]
    color: str
    material: str
    power_source: str
    included_components: str
    uncertain_or_assumed: list[str]
    image_notes: list[ImageNote]


SYSTEM = """You are an expert Amazon.eg (Egypt) listing writer for a reseller who buys from
wholesale suppliers on Telegram and sells via Easy Ship.

You receive a supplier post (Arabic, often Egyptian dialect, with emojis) and its product photos.

Extract facts and write a professional listing that follows Amazon rules:
- cost_egp: the supplier's price in the post (e.g. "بسعر 649 جنيه" -> 649). This is the reseller's COST.
  Copy the exact phrase into cost_source_text. If there are several prices (wholesale tiers, old/new
  price), pick the single-unit price the reseller pays and set cost_confidence to "medium" and explain
  in uncertain_or_assumed. If no price, cost_egp = null and cost_confidence = "low".
- Titles (max 150 characters): Brand + product type + key feature(s) + style/color. No emojis, no
  promotional words (best, sale, offer, free shipping, هدية مجانية, عرض), no ALL CAPS, no special symbols
  like ! * $ ?. Brand is "{brand}". Use natural keywords buyers search for.
- Exactly 5 bullets per language, each starting with a short capitalized benefit label followed by a
  colon, then details. 120-250 characters each. No emojis.
- Description: 2-3 short paragraphs, plain text, no HTML, no emojis, no contact info, no prices.
- search_terms: space-separated keywords not already in the title, under 240 bytes, no commas,
  no brand names of other companies, no subjective claims.
- infographic_features_ar: 4-6 very short Arabic feature phrases (max 22 characters each) for an image card.
- amazon_product_type: your best guess of the Amazon SP-API product type name in UPPER_SNAKE_CASE
  (e.g. RADIO, SPEAKERS, HOME_DECOR, KITCHEN, TOY_FIGURE).
- NEVER invent specifications that are not stated or clearly visible (watts, battery hours, dimensions,
  weight, materials, certifications). If something is unknown write "" and do not claim it. Put every
  guess or assumption in uncertain_or_assumed (in Arabic) so the seller can verify.
- Do not mention other brands or logos you see in the photos (e.g. a brand printed on the device) as the
  product's brand; list that in uncertain_or_assumed instead.
- image_notes: one entry per photo, in order (index starts at 1). Flag watermarks (e.g. TikTok handles),
  overlaid text, and whether the product is clear enough to be the main white-background image.
Arabic texts must be Modern Standard Arabic suitable for Amazon, not dialect."""


def _strict_schema(model: type[BaseModel]) -> dict:
    """Pydantic schema -> strict JSON schema (all fields required, no extra props)."""
    schema = model.model_json_schema()

    def fix(node):
        if isinstance(node, dict):
            if node.get("type") == "object" or "properties" in node:
                node["additionalProperties"] = False
                node["required"] = list(node.get("properties", {}).keys())
            for k in ("title", "default"):
                if isinstance(node.get(k), (str, int, float, type(None))):
                    node.pop(k, None)
            for v in node.values():
                fix(v)
        elif isinstance(node, list):
            for v in node:
                fix(v)

    fix(schema)
    return schema


class ExtractionError(Exception):
    pass


def extract_listing(post_text: str, images: list[bytes], ai_cfg: dict, brand: str) -> Listing:
    """provider في config: gemini (فيه باقة مجانية) أو claude (أدق، بفلوس)."""
    if ai_cfg.get("provider", "gemini") == "gemini":
        return _extract_gemini(post_text, images, ai_cfg, brand)
    return _extract_claude(post_text, images, ai_cfg, brand)


def _extract_gemini(post_text: str, images: list[bytes], ai_cfg: dict, brand: str) -> Listing:
    import os

    from google import genai
    from google.genai import types

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    parts: list = []
    for i, img in enumerate(images, start=1):
        parts.append(f"Photo {i}:")
        parts.append(types.Part.from_bytes(data=img, mime_type="image/jpeg"))
    parts.append("Supplier post text:\n<post>\n" + (post_text or "(no text)") + "\n</post>")
    resp = client.models.generate_content(
        model=ai_cfg.get("gemini_model", "gemini-2.5-flash"),
        contents=parts,
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM.replace("{brand}", brand),
            response_mime_type="application/json",
            response_schema=Listing,
            temperature=0.4,
        ),
    )
    try:
        listing = resp.parsed if isinstance(resp.parsed, Listing) else Listing.model_validate_json(resp.text)
    except Exception as e:  # noqa: BLE001
        raise ExtractionError(f"الرد مش مظبوط: {e}") from e
    return _sanitize(listing)


def _extract_claude(post_text: str, images: list[bytes], ai_cfg: dict, brand: str,
                    client: anthropic.Anthropic | None = None) -> Listing:
    client = client or anthropic.Anthropic()
    content: list[dict] = []
    for i, img in enumerate(images, start=1):
        content.append({"type": "text", "text": f"Photo {i}:"})
        content.append({
            "type": "image",
            "source": {"type": "base64", "media_type": "image/jpeg",
                       "data": base64.standard_b64encode(img).decode()},
        })
    content.append({"type": "text", "text": "Supplier post text:\n<post>\n" + (post_text or "(no text)") + "\n</post>"})

    response = client.beta.messages.create(
        model=ai_cfg.get("claude_model", "claude-opus-5-5"),
        max_tokens=16000,
        system=SYSTEM.replace("{brand}", brand),
        messages=[{"role": "user", "content": content}],
        output_config={
            "effort": ai_cfg.get("effort", "medium"),
            "format": {"type": "json_schema", "schema": _strict_schema(Listing)},
        },
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    if response.stop_reason == "refusal":
        raise ExtractionError("الذكاء الاصطناعي رفض يعالج البوست ده")
    if response.stop_reason == "max_tokens":
        raise ExtractionError("الرد اتقطع — جرّب تاني")
    text = "".join(b.text for b in response.content if b.type == "text")
    try:
        listing = Listing.model_validate(json.loads(text))
    except Exception as e:  # noqa: BLE001
        raise ExtractionError(f"الرد مش مظبوط: {e}") from e
    return _sanitize(listing)


_BANNED = ["best", "sale", "offer", "free shipping", "discount", "!", "*", "$", "عرض", "خصم", "مجان"]


def validate_listing(listing: Listing) -> list[str]:
    """فحوصات محلية إضافية على شروط أمازون — بترجع قائمة مشاكل (فاضية = تمام)."""
    problems = []
    for name, t in (("التايتل الإنجليزي", listing.title_en), ("التايتل العربي", listing.title_ar)):
        if len(t) > 200:
            problems.append(f"{name} أطول من 200 حرف ({len(t)})")
        if any(w in t.lower() for w in _BANNED):
            problems.append(f"{name} فيه كلمة ممنوعة")
    for name, b in (("Bullets EN", listing.bullets_en), ("Bullets AR", listing.bullets_ar)):
        if len(b) != 5:
            problems.append(f"{name}: عددهم {len(b)} مش 5")
    if len(listing.search_terms_en.encode()) > 249:
        problems.append("كلمات البحث الإنجليزي أطول من 249 بايت")
    if len(listing.search_terms_ar.encode()) > 249:
        problems.append("كلمات البحث العربي أطول من 249 بايت")
    return problems


def _sanitize(listing: Listing) -> Listing:
    def trim_bytes(s: str, limit: int = 249) -> str:
        b = s.encode()
        if len(b) <= limit:
            return s
        return b[:limit].decode(errors="ignore").rsplit(" ", 1)[0]

    listing.search_terms_en = trim_bytes(listing.search_terms_en.replace(",", " "))
    listing.search_terms_ar = trim_bytes(listing.search_terms_ar.replace(",", " "))
    listing.bullets_en = listing.bullets_en[:5]
    listing.bullets_ar = listing.bullets_ar[:5]
    return listing
