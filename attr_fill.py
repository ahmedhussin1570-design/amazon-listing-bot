"""تكملة الخانات الإجبارية لأي قسم على أمازون قبل رفع ASIN جديد.

كل Product Type على أمازون ليه شروط مختلفة (مثلاً القسم recommended_browse_nodes، وتصنيف
الشحنات الخطرة supplier_declared_dg_hz_regulation، والموديل، والوزن...). الملف ده:
1. يقرا شروط القسم (JSON Schema الرسمي من أمازون) ويطلع الخانات الناقصة، بما فيها الشروط
   اللي بتظهر بس في حالات معينة (if / then).
2. يملا اللي ليه قيمة ثابتة معروفة (مفيش بطاريات، مش مادة خطرة، قطعة واحدة...).
3. يسأل الذكاء الاصطناعي يملا الباقي من بيانات المنتج، ويتأكد إن كل قيمة مطابقة للشروط.
"""
from __future__ import annotations

import json
import logging
import os
import re

from jsonschema import Draft201909Validator

log = logging.getLogger("attr_fill")

# خانات مش هنملاها لوحدنا أبداً
NEVER_FILL = {
    "externally_assigned_product_identifier",  # الباركود — عندك إعفاء
    "merchant_suggested_asin",
    "child_parent_sku_relationship", "variation_theme", "parentage_level",
    "safety_data_sheet_url", "ghs", "hazmat",
}


def _validator(schema: dict) -> Draft201909Validator:
    return Draft201909Validator(schema)


def missing_required(schema: dict, attrs: dict) -> list[str]:
    """الخانات الإجبارية الناقصة (العادية + اللي بتتطلب بشروط)."""
    out = []
    for err in _validator(schema).iter_errors(attrs):
        if err.validator == "required" and not list(err.absolute_path):
            m = re.match(r"'([^']+)' is a required property", err.message)
            if m and m.group(1) not in attrs and m.group(1) not in out:
                out.append(m.group(1))
    return out


def invalid_attributes(schema: dict, attrs: dict) -> dict[str, str]:
    """الخانات اللي قيمتها مش مطابقة للشروط: {اسم الخانة: السبب}."""
    out = {}
    for err in _validator(schema).iter_errors(attrs):
        path = list(err.absolute_path)
        if path and isinstance(path[0], str) and path[0] not in out:
            out[path[0]] = err.message[:200]
    return out


def _prop_valid(schema: dict, name: str, value) -> bool:
    prop = schema.get("properties", {}).get(name)
    if prop is None:
        return False
    sub = dict(prop)
    sub["$defs"] = schema.get("$defs", {})
    return not list(Draft201909Validator(sub).iter_errors(value))


def _item_props(schema: dict, name: str) -> dict:
    return schema.get("properties", {}).get(name, {}).get("items", {}).get("properties", {})


def _wrap(schema: dict, name: str, inner: dict, ctx: dict) -> list[dict]:
    props = _item_props(schema, name)
    obj = dict(inner)
    if "marketplace_id" in props:
        obj.setdefault("marketplace_id", ctx["mp"])
    if "language_tag" in props:
        obj.setdefault("language_tag", ctx["en"])
    return [obj]


def _no_value(schema: dict, name: str):
    """قيمة «لأ» بالشكل اللي القسم ده عايزه (true/false أو no)."""
    v = _item_props(schema, name).get("value", {})
    enum = v.get("enum") or [x for a in v.get("anyOf", []) for x in a.get("enum", [])]
    if False in enum or v.get("type") == "boolean":
        return False
    for cand in ("no", "No", "false"):
        if cand in enum:
            return cand
    return False


def default_inner(schema: dict, name: str, ctx: dict) -> dict | None:
    """قيم ثابتة آمنة لخانات معروفة — None لو مالهاش قيمة ثابتة."""
    L, sku = ctx["listing"], ctx["sku"]
    if name == "supplier_declared_dg_hz_regulation":
        return {"value": "not_applicable"}
    if name in ("batteries_required", "batteries_included", "is_assembly_required",
                "is_expiration_dated_product", "contains_liquid_contents", "is_fragile"):
        if name == "is_fragile":
            return None
        return {"value": _no_value(schema, name)}
    if name in ("number_of_items", "item_package_quantity"):
        return {"value": 1}
    if name == "unit_count":
        return {"value": 1.0, "type": {"value": "count", "language_tag": ctx["en"]}}
    if name in ("model_number", "part_number"):
        return {"value": sku}
    if name == "model_name":
        return {"value": (L.title_en or sku)[:50]}
    if name == "manufacturer":
        return {"value": ctx["manufacturer"]}
    if name == "merchant_shipping_group":
        return {"value": ctx.get("shipping_template") or "legacy-template-id"}
    if name == "list_price":
        return {"currency": "EGP", "value_with_tax": float(ctx["price"])}
    if name == "recommended_browse_nodes" and ctx.get("browse_node"):
        return {"value": str(ctx["browse_node"])}
    if name == "item_type_keyword" and ctx.get("item_type_keyword"):
        return {"value": ctx["item_type_keyword"]}
    if name == "color" and L.color:
        return {"value": L.color}
    if name == "material" and L.material:
        return {"value": L.material}
    if name == "included_components" and L.included_components:
        return {"value": L.included_components}
    return None


def _compact(node, depth=0):
    """نسخة مختصرة من شروط الخانة عشان نبعتها للذكاء الاصطناعي."""
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            if k in ("examples", "editable", "hidden", "minUniqueItems", "maxUniqueItems", "selectors",
                     "$id", "enumNames"):
                continue
            if k == "description" and isinstance(v, str):
                v = v[:250]
            if k == "enum" and isinstance(v, list) and len(v) > 120:
                v = v[:120]
            out[k] = _compact(v, depth + 1)
        return out
    if isinstance(node, list):
        return [_compact(x, depth + 1) for x in node]
    return node


AI_PROMPT = """You fill required Amazon SP-API listing attributes for a new product on Amazon.eg.

Product:
{product}

Marketplace id: {mp}
Language tag to use for every language_tag field: {en}

Fill ONLY these attributes. For each one return the full attribute value exactly as the JSON schema below
describes it (an array of objects, include marketplace_id and language_tag where the schema has them).
{hints}
Rules:
- Use only facts from the product data. For enum fields pick the closest allowed value.
- If a physical number is unknown (weight, dimensions, capacity, wattage...), give a realistic conservative
  estimate for this product and add the attribute name to "estimated".
- Use metric units (centimeters, grams/kilograms) when the schema allows them.
- If an attribute truly cannot apply to this product, still give the most neutral valid value
  (for example "Not Applicable", "Multicolor", "One Size", "Standard").

Attribute schemas:
{schemas}

Answer with JSON only: {{"attributes": {{"<name>": [ ... ]}}, "estimated": ["<name>", ...]}}"""


def _ai_json(prompt: str, ai_cfg: dict) -> dict:
    if ai_cfg.get("provider", "gemini") == "gemini":
        from google import genai
        from google.genai import types
        client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
        resp = client.models.generate_content(
            model=ai_cfg.get("gemini_model", "gemini-2.5-flash"), contents=prompt,
            config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.2))
        text = resp.text
    else:
        import anthropic
        resp = anthropic.Anthropic().messages.create(
            model=ai_cfg.get("claude_model", "claude-opus-5-5"), max_tokens=8000,
            messages=[{"role": "user", "content": prompt}])
        text = "".join(b.text for b in resp.content if b.type == "text")
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    return json.loads(text)


def _product_summary(ctx: dict) -> str:
    L = ctx["listing"]
    return json.dumps({
        "title": L.title_en, "title_ar": L.title_ar, "bullets": L.bullets_en,
        "description": L.description_en[:1200], "category": L.category, "color": L.color,
        "material": L.material, "power_source": L.power_source,
        "included_components": L.included_components, "supplier_post": (ctx.get("post_text") or "")[:1500],
        "brand": ctx.get("brand"), "product_type": ctx.get("ptype"),
    }, ensure_ascii=False, indent=1)


def ai_fill(schema: dict, names: list[str], ctx: dict, ai_cfg: dict, hints: dict[str, str] | None = None,
            ai_json=_ai_json) -> tuple[dict, list[str]]:
    """يرجع {الخانة: القيمة} للقيم اللي طلعت مطابقة للشروط بس، وقائمة القيم التقديرية."""
    names = [n for n in names if n in schema.get("properties", {}) and n not in NEVER_FILL]
    if not names:
        return {}, []
    schemas = {n: _compact(schema["properties"][n]) for n in names}
    defs = {"$defs": {"marketplace_id": ctx["mp"], "language_tag": ctx["en"]}}
    hint_txt = ""
    if hints:
        hint_txt = "Amazon rejected earlier values with these messages:\n" + "\n".join(
            f"- {k}: {v}" for k, v in hints.items() if k in names) + "\n"
    prompt = AI_PROMPT.format(product=_product_summary(ctx), mp=ctx["mp"], en=ctx["en"], hints=hint_txt,
                              schemas=json.dumps({**schemas, **defs}, ensure_ascii=False)[:60000])
    try:
        ans = ai_json(prompt, ai_cfg)
    except Exception as e:  # noqa: BLE001
        log.warning("ai fill failed: %s", e)
        return {}, []
    got, estimated = {}, []
    for n, v in (ans.get("attributes") or {}).items():
        if n not in names:
            continue
        if isinstance(v, dict):
            v = [v]
        if not isinstance(v, list):
            continue
        for obj in v:
            if isinstance(obj, dict):
                props = _item_props(schema, n)
                if "marketplace_id" in props:
                    obj["marketplace_id"] = ctx["mp"]
                if "language_tag" in props and "language_tag" not in obj:
                    obj["language_tag"] = ctx["en"]
        if _prop_valid(schema, n, v):
            got[n] = v
            if n in (ans.get("estimated") or []):
                estimated.append(n)
        else:
            log.info("ai value for %s not valid: %s", n, v)
    return got, estimated


def complete_attributes(attrs: dict, schema: dict, ctx: dict, ai_cfg: dict, ai_json=_ai_json) -> dict:
    """يكمّل الخانات الناقصة. بيرجع تقرير: filled / estimated / missing."""
    report = {"filled": [], "estimated": [], "missing": []}
    # شيل أي خانة مش موجودة في شروط القسم ده (أمازون بيرفضها)
    allowed = set(schema.get("properties", {}))
    for k in [k for k in attrs if allowed and k not in allowed]:
        attrs.pop(k)
    # شيل الخانات الاختيارية اللي قيمتها مش مطابقة (زي لون فاضي)
    for k in list(invalid_attributes(schema, attrs)):
        if k not in schema.get("required", []) and k not in ("purchasable_offer", "fulfillment_availability"):
            attrs.pop(k, None)

    for _ in range(4):
        missing = [m for m in missing_required(schema, attrs) if m not in NEVER_FILL]
        if not missing:
            break
        need_ai = []
        for m in missing:
            inner = default_inner(schema, m, ctx)
            val = _wrap(schema, m, inner, ctx) if inner is not None else None
            if val is not None and _prop_valid(schema, m, val):
                attrs[m] = val
                report["filled"].append(m)
            else:
                need_ai.append(m)
        if need_ai:
            got, est = ai_fill(schema, need_ai, ctx, ai_cfg, ai_json=ai_json)
            attrs.update(got)
            report["filled"] += list(got)
            report["estimated"] += est
            if not got and len(need_ai) == len(missing):
                break
    report["missing"] = [m for m in missing_required(schema, attrs) if m not in NEVER_FILL]
    return report
