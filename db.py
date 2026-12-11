"""قاعدة بيانات بسيطة تسجل كل منتج: الكوست والسعر والحالة — وتمنع تكرار نفس البوست."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime
from pathlib import Path

DB_PATH = Path(__file__).parent / "data" / "listings.db"


def conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(exist_ok=True)
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    c.execute("""CREATE TABLE IF NOT EXISTS products (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        fingerprint TEXT UNIQUE,
        sku TEXT UNIQUE,
        created_at TEXT,
        status TEXT,
        cost REAL,
        price REAL,
        net_profit REAL,
        title_ar TEXT,
        title_en TEXT,
        product_type TEXT,
        listing_json TEXT,
        amazon_response TEXT
    )""")
    return c


def fingerprint(text: str, photo_ids: list[str]) -> str:
    h = hashlib.sha256()
    h.update((text or "").strip().encode())
    for p in sorted(photo_ids):
        h.update(p.encode())
    return h.hexdigest()[:24]


def find_by_fingerprint(fp: str):
    with conn() as c:
        return c.execute("SELECT * FROM products WHERE fingerprint=?", (fp,)).fetchone()


def next_sku(prefix: str) -> str:
    today = datetime.now().strftime("%y%m%d")
    with conn() as c:
        n = c.execute("SELECT COUNT(*) FROM products WHERE sku LIKE ?", (f"{prefix}-{today}-%",)).fetchone()[0]
    return f"{prefix}-{today}-{n + 1:03d}"


def save(fp: str, sku: str, status: str, cost: float, price: float, net: float, listing, product_type: str,
         amazon_response: dict | None = None):
    with conn() as c:
        c.execute("""INSERT INTO products (fingerprint, sku, created_at, status, cost, price, net_profit,
                     title_ar, title_en, product_type, listing_json, amazon_response)
                     VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                     ON CONFLICT(sku) DO UPDATE SET status=excluded.status, price=excluded.price,
                     net_profit=excluded.net_profit, amazon_response=excluded.amazon_response""",
                  (fp, sku, datetime.now().isoformat(timespec="seconds"), status, cost, price, net,
                   listing.title_ar, listing.title_en, product_type, listing.model_dump_json(),
                   json.dumps(amazon_response or {}, ensure_ascii=False)))
