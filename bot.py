"""بوت تليجرام: فوروارد بوست المورد ⟵ ليستنج كامل جاهز ⟵ زرار واحد يرفعه على أمازون."""
from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import uuid
from pathlib import Path

import yaml
from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Update
from telegram.constants import ParseMode
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler,
                          filters)

import db
import gemini_images
import images as imgs
from extractor import ExtractionError, extract_listing, validate_listing
from pricing import breakdown_for_price, calculate_price

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")

CONFIG_PATH = Path(__file__).parent / "config.yaml"
OWNER_ID = int(os.environ["TELEGRAM_OWNER_ID"])
DRY_RUN = os.environ.get("DRY_RUN", "0") == "1"
GROUP_WAIT_SEC = 2.5


def load_cfg() -> dict:
    return yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))


def save_cfg(cfg: dict):
    CONFIG_PATH.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")


def owner_only(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not update.effective_user or update.effective_user.id != OWNER_ID:
            return
        return await func(update, context)
    return wrapper


def keyboard(job_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ انشر على أمازون", callback_data=f"pub:{job_id}")],
        [InlineKeyboardButton("✏️ غيّر السعر", callback_data=f"price:{job_id}"),
         InlineKeyboardButton("💰 غيّر الكوست", callback_data=f"cost:{job_id}")],
        [InlineKeyboardButton("🔄 اكتب من جديد", callback_data=f"regen:{job_id}"),
         InlineKeyboardButton("❌ الغي", callback_data=f"cancel:{job_id}")],
    ])


# ---------------- استقبال البوستات ----------------

@owner_only
async def on_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if await _maybe_number_reply(update, context):
        return
    key = msg.media_group_id or f"single-{msg.message_id}"
    groups = context.chat_data.setdefault("groups", {})
    g = groups.setdefault(key, {"text": "", "photo_file_ids": [], "photo_uids": [], "scheduled": False})
    if msg.caption or msg.text:
        g["text"] += ("\n" if g["text"] else "") + (msg.caption or msg.text)
    if msg.photo:
        g["photo_file_ids"].append(msg.photo[-1].file_id)
        g["photo_uids"].append(msg.photo[-1].file_unique_id)
    if not g["scheduled"]:
        g["scheduled"] = True
        context.job_queue.run_once(_group_ready, GROUP_WAIT_SEC, chat_id=msg.chat_id,
                                   data={"key": key}, name=f"grp-{key}")


async def _group_ready(context: ContextTypes.DEFAULT_TYPE):
    chat_id = context.job.chat_id
    chat_data = context.application.chat_data[chat_id]
    g = chat_data.get("groups", {}).pop(context.job.data["key"], None)
    if not g:
        return
    # الصور اللي بتيجي لوحدها بعد النص بثواني بنضمها للبوست اللي قبلها
    pending = chat_data.get("pending_text")
    if not g["photo_file_ids"]:
        chat_data["pending_text"] = g["text"]
        await context.bot.send_message(chat_id, "📝 وصلني الكلام. ابعت صور المنتج (فوروارد) وأنا هكمل.")
        return
    if pending and not g["text"]:
        g["text"] = pending
    chat_data.pop("pending_text", None)
    await process_post(context, chat_id, g["text"], g["photo_file_ids"], g["photo_uids"])


async def process_post(context, chat_id: int, text: str, file_ids: list[str], uids: list[str], force=False):
    fp = db.fingerprint(text, uids)
    existing = db.find_by_fingerprint(fp)
    if existing and not force:
        await context.bot.send_message(
            chat_id, f"⚠️ المنتج ده اترفع قبل كده (SKU: {existing['sku']}, الحالة: {existing['status']}).",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("كمّل برضه", callback_data=f"dup:{fp}")]]))
        context.bot_data.setdefault("dups", {})[fp] = (text, file_ids, uids)
        return

    status = await context.bot.send_message(chat_id, "⏳ بقرا البوست وبكتب الليستنج...")
    photos = []
    for fid in file_ids:
        f = await context.bot.get_file(fid)
        photos.append(bytes(await f.download_as_bytearray()))

    cfg = load_cfg()
    try:
        listing = await asyncio.to_thread(extract_listing, text, photos, cfg["ai"], cfg["amazon"]["brand"])
    except ExtractionError as e:
        await status.edit_text(f"❌ {e}")
        return
    except Exception as e:  # noqa: BLE001
        log.exception("extract failed")
        await status.edit_text(f"❌ حصل خطأ في قراءة البوست: {e}")
        return

    await status.edit_text("🖼️ بجهز الصور...")
    notes = {n.index: n for n in listing.image_notes}
    main_idx = next((i - 1 for i, n in sorted(notes.items()) if n.good_for_main_image), 0)
    # صور المورد اللي عليها علامة مائية مش هتتحط — وبدالها صور نضيفة من Gemini
    skip = {n.index - 1 for n in listing.image_notes if n.has_watermark or n.has_text_overlay}
    ai_images, ai_notes = [], []
    gem_cfg = cfg.get("gemini", {})
    if gem_cfg.get("enabled") and os.environ.get("GEMINI_API_KEY"):
        await status.edit_text("🎨 بعمل صور نضيفة بـ Gemini وبراجعها...")
        try:
            ai_images, ai_notes = await asyncio.to_thread(
                gemini_images.clean_images, photos[main_idx], listing.title_en, gem_cfg, cfg["ai"])
        except Exception as e:  # noqa: BLE001
            log.exception("gemini failed")
            ai_notes = [f"Gemini فشل: {e}"]
        await status.edit_text("🖼️ بجهز باقي الصور...")
    try:
        image_set = await asyncio.to_thread(imgs.build_set, photos, main_idx, listing.infographic_features_ar,
                                            listing.product_name_ar, cfg["images"], skip, ai_images)
    except Exception as e:  # noqa: BLE001
        log.exception("images failed")
        await status.edit_text(f"❌ مشكلة في تجهيز الصور: {e}")
        return

    job_id = uuid.uuid4().hex[:10]
    job = {"text": text, "photos": photos, "uids": uids, "fp": fp, "listing": listing,
           "images": image_set, "category": listing.category, "breakdown": None,
           "skipped_photos": sorted(i + 1 for i in skip), "ai_notes": ai_notes}
    if listing.cost_egp:
        job["breakdown"] = calculate_price(float(listing.cost_egp), cfg["pricing"], listing.category)
    context.bot_data.setdefault("jobs", {})[job_id] = job
    await status.delete()
    await send_preview(context, chat_id, job_id)


async def send_preview(context, chat_id: int, job_id: str):
    job = context.bot_data["jobs"][job_id]
    L = job["listing"]
    media = [InputMediaPhoto(io.BytesIO(b), caption=(f"{i + 1}. {name}")) for i, (name, b) in enumerate(job["images"])]
    await context.bot.send_media_group(chat_id, media[:10])

    warnings = list(L.uncertain_or_assumed)
    warnings += validate_listing(L)
    warnings += job.get("ai_notes", [])
    if job.get("skipped_photos"):
        warnings.append(f"صور المورد رقم {job['skipped_photos']} عليها علامة مائية/كتابة فاتشالت من الليستنج.")
    if len(job["images"]) < 5:
        warnings.append(f"عدد الصور {len(job['images'])} بس — أمازون بيفضل 5 أو أكتر.")
    if L.cost_confidence != "high":
        warnings.append(f"اتأكد من الكوست — لقيته في: «{L.cost_source_text}»")

    parts = [
        f"<b>🇬🇧 {esc(L.title_en)}</b>",
        f"<b>🇪🇬 {esc(L.title_ar)}</b>",
        "",
        "\n".join(f"• {esc(b)}" for b in L.bullets_ar),
        "",
        f"🔎 {esc(L.search_terms_ar)}",
        "",
        job["breakdown"].arabic_summary() if job["breakdown"] else "❗ الكوست مش مكتوب في البوست — دوس «غيّر الكوست» وابعته.",
    ]
    if warnings:
        parts += ["", "⚠️ <b>راجع قبل النشر:</b>"] + [f"– {esc(w)}" for w in warnings]
    text = "\n".join(parts)
    if len(text) > 4000:
        text = text[:3990] + "…"
    await context.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, reply_markup=keyboard(job_id))


def esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ---------------- الزراير ----------------

@owner_only
async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    action, job_id = q.data.split(":", 1)
    job_id, _, idx = job_id.partition("|")
    chat_id = q.message.chat_id

    if action == "dup":
        data = context.bot_data.get("dups", {}).pop(job_id, None)
        if data:
            await process_post(context, chat_id, *data, force=True)
        return

    job = context.bot_data.get("jobs", {}).get(job_id)
    if not job:
        await q.message.reply_text("المنتج ده مش موجود في الذاكرة (يمكن البوت اتعمله ريستارت). ابعت البوست تاني.")
        return

    if action == "cancel":
        context.bot_data["jobs"].pop(job_id, None)
        await q.edit_message_reply_markup(None)
        await q.message.reply_text("اتلغى ❌")
    elif action in ("price", "cost"):
        context.user_data["awaiting"] = (action, job_id)
        await q.message.reply_text("ابعت السعر النهائي بالجنيه:" if action == "price" else "ابعت الكوست بالجنيه:")
    elif action == "regen":
        await q.edit_message_reply_markup(None)
        context.bot_data["jobs"].pop(job_id, None)
        await regenerate(context, chat_id, job)
    elif action == "pub":
        if not job["breakdown"]:
            await q.message.reply_text("❗ لازم الكوست الأول — دوس «غيّر الكوست».")
            return
        await q.edit_message_reply_markup(None)
        await choose_mode(context, chat_id, job_id)
    elif action == "match":
        cand = job["candidates"][int(idx)]
        await q.edit_message_reply_markup(None)
        await publish(context, chat_id, job_id, mode="offer", asin=cand["asin"], ptype=cand.get("product_type"))
    elif action == "asin":
        context.user_data["awaiting"] = ("asin", job_id)
        await q.message.reply_text("ابعت الـ ASIN (10 حروف وأرقام، زي B0XXXXXXXX):")
    elif action == "new":
        await q.message.reply_text(
            "⚠️ قبل ما تعمل ASIN جديد اتأكد إن المنتج مش موجود على أمازون بنفس الشكل.\n"
            "أمازون بيمنع تكرار صفحة لنفس المنتج، والمخالفة ممكن توقف الحساب.\n"
            "ASIN جديد يبقى سليم لو: عندك براند مسجل، أو المنتج مختلف فعلاً (باكدج / بندل / مواصفات).",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ متأكد — المنتج مش موجود / براند خاص", callback_data=f"newok:{job_id}")],
                [InlineKeyboardButton("↩️ رجوع", callback_data=f"pub:{job_id}")],
            ]))
    elif action == "newok":
        await q.edit_message_reply_markup(None)
        await publish(context, chat_id, job_id, mode="new")


async def choose_mode(context, chat_id: int, job_id: str):
    """قبل النشر: ندوّر في كتالوج أمازون على نفس المنتج عشان نبيع عليه بدل ما نكرره."""
    job = context.bot_data["jobs"][job_id]
    L = job["listing"]
    cands = []
    if not DRY_RUN:
        from amazon_sp import SPAPI
        try:
            api = SPAPI(load_cfg()["amazon"])
            status = await context.bot.send_message(chat_id, "🔎 بدوّر على المنتج في أمازون...")
            cands = await asyncio.to_thread(api.search_catalog, L.title_en)
            await status.delete()
        except Exception as e:  # noqa: BLE001
            log.warning("catalog search failed: %s", e)
            await context.bot.send_message(chat_id, f"⚠️ البحث في أمازون فشل: {e}")
    job["candidates"] = cands

    for i, c in enumerate(cands):
        cap = f"{i + 1}. {c['title'][:180]}\nBrand: {c['brand']}\nASIN: {c['asin']}"
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"✅ ده نفس المنتج — بيع عليه", callback_data=f"match:{job_id}|{i}")]])
        if c.get("image"):
            await context.bot.send_photo(chat_id, c["image"], caption=cap, reply_markup=kb)
        else:
            await context.bot.send_message(chat_id, cap, reply_markup=kb)

    head = ("لقيت المنتجات دي على أمازون. لو واحد منهم هو نفس منتجك دوس «بيع عليه» — ده الآمن والأسرع."
            if cands else "مالقيتش المنتج على أمازون بالبحث التلقائي.")
    await context.bot.send_message(chat_id, head, reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton("🔢 عندي الـ ASIN — هكتبه", callback_data=f"asin:{job_id}")],
        [InlineKeyboardButton("🆕 منتج جديد (ASIN جديد)", callback_data=f"new:{job_id}")],
        [InlineKeyboardButton("❌ الغي", callback_data=f"cancel:{job_id}")],
    ]))


async def regenerate(context, chat_id, job):
    cfg = load_cfg()
    status = await context.bot.send_message(chat_id, "🔄 بكتب نسخة جديدة...")
    listing = await asyncio.to_thread(extract_listing, job["text"], job["photos"], cfg["ai"], cfg["amazon"]["brand"])
    job["listing"] = listing
    if listing.cost_egp and not job.get("manual_cost"):
        job["breakdown"] = calculate_price(float(listing.cost_egp), cfg["pricing"], listing.category)
    job_id = uuid.uuid4().hex[:10]
    context.bot_data.setdefault("jobs", {})[job_id] = job
    await status.delete()
    await send_preview(context, chat_id, job_id)


async def _maybe_number_reply(update: Update, context) -> bool:
    awaiting = context.user_data.get("awaiting")
    msg = update.effective_message
    if not awaiting or not msg.text or msg.forward_origin:
        return False
    action, job_id = awaiting
    if action == "asin":
        asin = msg.text.strip().upper()
        if not re.fullmatch(r"[A-Z0-9]{10}", asin):
            await msg.reply_text("ده مش ASIN صحيح — لازم 10 حروف/أرقام زي B0XXXXXXXX")
            return True
        context.user_data.pop("awaiting", None)
        if job_id in context.bot_data.get("jobs", {}):
            await publish(context, msg.chat_id, job_id, mode="offer", asin=asin)
        return True
    try:
        value = float(msg.text.strip().replace(",", "").translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")))
    except ValueError:
        await msg.reply_text("ابعت رقم بس 🙏")
        return True
    context.user_data.pop("awaiting", None)
    job = context.bot_data["jobs"].get(job_id)
    if not job:
        return True
    cfg = load_cfg()["pricing"]
    if action == "cost":
        job["manual_cost"] = True
        job["listing"].cost_egp = value
        job["listing"].cost_confidence = "high"
        job["breakdown"] = calculate_price(value, cfg, job["category"])
    else:
        cost = job["listing"].cost_egp or 0
        bd = breakdown_for_price(value, cost, cfg, job["category"])
        job["breakdown"] = bd
        if bd.net_profit < 0:
            await msg.reply_text(f"🚨 السعر ده هيخسرك {abs(bd.net_profit):,.0f} ج في القطعة!")
    await msg.reply_text(job["breakdown"].arabic_summary(), reply_markup=keyboard(job_id))
    return True


async def publish(context, chat_id: int, job_id: str, mode: str = "new", asin: str | None = None,
                  ptype: str | None = None):
    """mode="offer": بيع على ASIN موجود (سعر + كمية بس). mode="new": صفحة منتج جديدة كاملة."""
    job = context.bot_data["jobs"][job_id]
    cfg = load_cfg()
    L, bd = job["listing"], job["breakdown"]
    sku = db.next_sku(cfg["amazon"]["sku_prefix"])
    what = f"عرض على ASIN {asin}" if mode == "offer" else "منتج جديد"
    status = await context.bot.send_message(chat_id, f"🚀 بجهز الرفع ({what})... SKU: {sku}")
    requirements = "LISTING_OFFER_ONLY" if mode == "offer" else "LISTING"

    if DRY_RUN:
        from amazon_sp import SPAPI
        fake = SPAPI.__new__(SPAPI)
        fake.cfg, fake.mp = cfg["amazon"], cfg["amazon"]["marketplace_id"]
        if mode == "offer":
            attrs = fake.build_offer_attributes(asin, bd.price)
        else:
            attrs = fake.build_attributes(L, bd.price, [f"https://example.com/{sku}/{i}.jpg" for i in range(len(job["images"]))])
        payload = {"productType": ptype or L.amazon_product_type, "requirements": requirements, "attributes": attrs}
        db.save(job["fp"], sku, f"dry_run_{mode}", bd.cost, bd.price, bd.net_profit, L, payload["productType"])
        await status.edit_text(f"🧪 وضع التجربة (DRY_RUN) — {what}: مفيش رفع حقيقي. ده الـ payload اللي كان هيتبعت:")
        await context.bot.send_document(chat_id, io.BytesIO(json.dumps(payload, ensure_ascii=False, indent=2).encode()),
                                        filename=f"{sku}.json")
        return

    from amazon_sp import SPAPI, AmazonError, error_attributes, errors_of, language_problem, warnings_of
    auto_note = ""
    try:
        api = SPAPI(cfg["amazon"])
        if mode == "offer":
            item = await asyncio.to_thread(api.get_catalog_item, asin)
            ptype = ptype or item.get("product_type") or "PRODUCT"
            attrs = api.build_offer_attributes(asin, bd.price)
            await status.edit_text("🔍 فحص تجريبي مع أمازون...")
            preview = await asyncio.to_thread(api.put_listing, sku, ptype, attrs, True, requirements)
        else:
            await status.edit_text("☁️ برفع الصور...")
            urls = await asyncio.to_thread(api.upload_images, sku, job["images"])
            await status.edit_text("🧭 بحدد القسم والتصنيف المناسب على أمازون...")
            ptype, attrs, preview, auto_note = await asyncio.to_thread(
                prepare_new_listing, api, cfg, job, L, bd, sku, urls)

        errs = errors_of(preview)
        if errs:
            db.save(job["fp"], sku, "validation_failed", bd.cost, bd.price, bd.net_profit, L, ptype, preview)
            await status.edit_text(
                f"❌ أمازون رفض الفحص التجريبي (القسم: {ptype}) — ماتنشرش حاجة. المشاكل:\n"
                + "\n".join(f"– {e}" for e in errs[:15]) + (f"\n\n{auto_note}" if auto_note else ""))
            await context.bot.send_message(chat_id, "تقدر تعدّل وتجرّب تاني:", reply_markup=keyboard(job_id))
            return

        await status.edit_text("📤 بنشر...")
        resp = await asyncio.to_thread(api.put_listing, sku, ptype, attrs, False, requirements)
        db.save(job["fp"], sku, resp.get("status", "UNKNOWN"), bd.cost, bd.price, bd.net_profit, L, ptype, resp)
        if errors_of(resp):
            await status.edit_text("❌ أمازون رفض النشر:\n" + "\n".join(f"– {e}" for e in errors_of(resp)[:15]))
            await context.bot.send_message(chat_id, "تقدر تعدّل وتجرّب تاني:", reply_markup=keyboard(job_id))
            return
        warns = warnings_of(preview) + warnings_of(resp)
        msg = (f"✅ اتبعت لأمازون ({what})!\nSKU: {sku}\nالنوع: {ptype}\nالسعر: {bd.price:,.0f} ج — ربحك {bd.net_profit:,.0f} ج\n"
               f"الحالة: {resp.get('status')}\nهبلغك لما يبقى live (عادة 5–15 دقيقة).")
        if auto_note:
            msg += f"\n\n{auto_note}"
        if warns:
            msg += "\n\nتنبيهات:\n" + "\n".join(f"– {w}" for w in warns[:8])
        await status.edit_text(msg[:4000])
        context.job_queue.run_once(check_status, 600, chat_id=chat_id, data={"sku": sku, "tries": 0})
        context.bot_data["jobs"].pop(job_id, None)
    except AmazonError as e:
        await status.edit_text(f"❌ خطأ من أمازون:\n{e}")
    except KeyError as e:
        await status.edit_text(f"❌ ناقص إعداد في ملف .env: {e}")
    except Exception as e:  # noqa: BLE001
        log.exception("publish failed")
        await status.edit_text(f"❌ حصل خطأ وقت الرفع: {e}")


def prepare_new_listing(api, cfg: dict, job: dict, L, bd, sku: str, urls: list[str]):
    """ASIN جديد: يحدد القسم، يقرا شروطه، يكمّل كل الخانات الإجبارية، ويعمل فحص تجريبي
    ويصلّح اللي أمازون يعترض عليه (لحد 3 محاولات). بيرجع (القسم، الخانات، نتيجة الفحص، ملاحظة)."""
    from amazon_sp import error_attributes, errors_of, language_problem
    from attr_fill import ai_fill, complete_attributes

    similar = api.similar_items(L.title_en)
    ptype = api.resolve_product_type(L.amazon_product_type, L.title_en, [s["product_type"] for s in similar])
    try:
        schema = api.get_schema(ptype)
    except Exception as e:  # noqa: BLE001
        log.warning("schema for %s failed: %s", ptype, e)
        schema = None
    en, ar = api.language_tags(ptype, schema)
    attrs = api.build_attributes(L, bd.price, urls, en=en, ar=ar)
    ctx = {"listing": L, "sku": sku, "price": bd.price, "mp": api.mp, "en": en, "ptype": ptype,
           "brand": cfg["amazon"]["brand"], "manufacturer": cfg["amazon"]["manufacturer"],
           "shipping_template": cfg["amazon"].get("shipping_template"),
           "browse_node": api.pick_browse_node(similar, ptype), "post_text": job.get("text", "")}
    report = {"filled": [], "estimated": [], "missing": []}
    if schema:
        report = complete_attributes(attrs, schema, ctx, cfg["ai"])
    elif ctx["browse_node"]:
        attrs["recommended_browse_nodes"] = [{"value": ctx["browse_node"], "marketplace_id": api.mp}]
        attrs["supplier_declared_dg_hz_regulation"] = [{"value": "not_applicable", "marketplace_id": api.mp}]

    preview = api.put_listing(sku, ptype, attrs, True, "LISTING")
    for _ in range(3):
        if not errors_of(preview):
            break
        if ar and language_problem(preview):
            # أمازون مش قابل العربي في القسم ده — نرفع بالإنجليزي بس
            log.info("dropping arabic content: %s", errors_of(preview))
            for k, v in list(attrs.items()):
                if isinstance(v, list):
                    attrs[k] = [x for x in v if not (isinstance(x, dict) and x.get("language_tag") == ar)]
            ar = None
            preview = api.put_listing(sku, ptype, attrs, True, "LISTING")
            continue
        bad = error_attributes(preview)
        if not bad or not schema:
            break
        got, est = ai_fill(schema, list(bad), ctx, cfg["ai"], hints=bad)
        if not got:
            break
        attrs.update(got)
        report["filled"] += [g for g in got if g not in report["filled"]]
        report["estimated"] += [e for e in est if e not in report["estimated"]]
        preview = api.put_listing(sku, ptype, attrs, True, "LISTING")

    note = ""
    if report["filled"]:
        note = "🧩 كمّلت خانات أمازون الإجبارية لوحدي: " + "، ".join(report["filled"][:20])
    if report["estimated"]:
        note += "\n📏 قيم تقديرية راجعها في Seller Central: " + "، ".join(report["estimated"])
    return ptype, attrs, preview, note


async def check_status(context: ContextTypes.DEFAULT_TYPE):
    from amazon_sp import SPAPI, errors_of
    sku, tries = context.job.data["sku"], context.job.data["tries"]
    api = SPAPI(load_cfg()["amazon"])
    try:
        r = await asyncio.to_thread(api.get_listing, sku)
    except Exception as e:  # noqa: BLE001
        r = {"issues": [{"severity": "ERROR", "code": "CHECK", "message": str(e)}]}
    asin = next((s.get("asin") for s in r.get("summaries", []) if s.get("asin")), None)
    errs = errors_of(r)
    if asin:
        await context.bot.send_message(context.job.chat_id, f"🎉 {sku} بقى live!\nASIN: {asin}\nhttps://www.amazon.eg/dp/{asin}")
    elif errs:
        await context.bot.send_message(context.job.chat_id, f"⚠️ {sku} عليه مشاكل من أمازون:\n" + "\n".join(errs[:10]))
    elif tries < 5:
        context.job_queue.run_once(check_status, 900, chat_id=context.job.chat_id, data={"sku": sku, "tries": tries + 1})
    else:
        await context.bot.send_message(context.job.chat_id, f"⌛ {sku} لسه بيتعالج — شوفه في Seller Central.")


# ---------------- أوامر ----------------

@owner_only
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    p = load_cfg()["pricing"]
    await update.message.reply_text(
        "أهلاً 👋 اعمل فوروارد لبوست المنتج من قناة المورد (الصور + الكلام) وأنا هجهز الليستنج.\n\n"
        f"نسبة الربح الحالية: {p['profit_pct']:.0%}\n"
        "الأوامر:\n/profit 35 — تغيير نسبة الربح\n/ship 45 — رسوم Easy Ship\n/settings — عرض الإعدادات"
        + ("\n\n🧪 شغال في وضع التجربة DRY_RUN" if DRY_RUN else ""))


@owner_only
async def cmd_profit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _set_number(update, context, "profit_pct", pct=True)


@owner_only
async def cmd_ship(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _set_number(update, context, "easy_ship_fee_egp")


async def _set_number(update, context, key, pct=False):
    try:
        v = float(context.args[0])
    except (IndexError, ValueError):
        await update.message.reply_text("مثال: /profit 40")
        return
    cfg = load_cfg()
    cfg["pricing"][key] = v / 100 if pct else v
    save_cfg(cfg)
    await update.message.reply_text(f"✅ اتغيرت: {key} = {cfg['pricing'][key]}")


@owner_only
async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("<pre>" + esc(yaml.safe_dump(load_cfg()["pricing"], allow_unicode=True)) + "</pre>",
                                    parse_mode=ParseMode.HTML)


def start_image_server():
    """سيرفر صغير يعرض صور المنتجات لأمازون (بديل مجاني لـ S3)."""
    import functools
    import threading
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

    from amazon_sp import PUBLIC_DIR
    PUBLIC_DIR.mkdir(parents=True, exist_ok=True)

    class Handler(SimpleHTTPRequestHandler):
        def list_directory(self, path):  # ممنوع عرض قائمة الملفات
            self.send_error(404)

        def log_message(self, *a):
            pass

    port = int(os.environ.get("IMAGE_SERVER_PORT", "8080"))
    srv = ThreadingHTTPServer(("0.0.0.0", port), functools.partial(Handler, directory=str(PUBLIC_DIR)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log.info("image server on :%s", port)


def main():
    if not os.environ.get("S3_BUCKET") and os.environ.get("PUBLIC_BASE_URL"):
        start_image_server()
    app = Application.builder().token(os.environ["TELEGRAM_BOT_TOKEN"]).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("profit", cmd_profit))
    app.add_handler(CommandHandler("ship", cmd_ship))
    app.add_handler(CommandHandler("settings", cmd_settings))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler((filters.PHOTO | filters.TEXT) & ~filters.COMMAND, on_post))
    log.info("bot started (dry_run=%s)", DRY_RUN)
    app.run_polling()


if __name__ == "__main__":
    main()
