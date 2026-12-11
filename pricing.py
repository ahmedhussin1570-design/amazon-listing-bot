"""حساب سعر البيع على أمازون بحيث يفضل صافي ربحك ثابت بعد كل الرسوم.

العمولة بتتحسب على سعر البيع نفسه، فالمعادلة:
    P = (الكوست + الربح + مصاريف إضافية + (1+VAT)×(رسوم ثابتة + شحن)) ÷ (1 − عمولة×(1+VAT))
وبعد التقريب لفوق بنعيد الحساب ونتأكد إن الربح ما قلّش عن المطلوب.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, asdict


@dataclass
class PriceBreakdown:
    cost: float
    price: float
    referral_fee: float
    closing_fee: float
    shipping_fee: float
    vat_on_fees: float
    extra_cost: float
    net_profit: float
    profit_pct_on_cost: float
    referral_pct: float

    def as_dict(self) -> dict:
        return asdict(self)

    def arabic_summary(self) -> str:
        return (
            f"💰 الكوست: {self.cost:,.0f} ج\n"
            f"🏷️ سعر البيع: {self.price:,.0f} ج\n"
            f"   − عمولة أمازون ({self.referral_pct:.0%}): {self.referral_fee:,.2f}\n"
            f"   − رسوم Easy Ship: {self.shipping_fee:,.2f}\n"
            f"   − رسوم ثابتة: {self.closing_fee:,.2f}\n"
            f"   − ضريبة على الرسوم: {self.vat_on_fees:,.2f}\n"
            f"   − مصاريف إضافية: {self.extra_cost:,.2f}\n"
            f"✅ صافي الربح: {self.net_profit:,.2f} ج ({self.profit_pct_on_cost:.1%} من الكوست)"
        )


def _referral_pct(cfg: dict, category: str | None) -> float:
    by_cat = cfg.get("referral_pct_by_category") or {}
    if category and category.lower() in by_cat:
        return float(by_cat[category.lower()])
    return float(cfg["referral_pct_default"])


def breakdown_for_price(price: float, cost: float, cfg: dict, category: str | None = None) -> PriceBreakdown:
    r = _referral_pct(cfg, category)
    v = float(cfg.get("vat_on_fees_pct", 0))
    referral = max(r * price, float(cfg.get("referral_min_egp", 0)))
    closing = float(cfg.get("closing_fee_egp", 0))
    ship = float(cfg.get("easy_ship_fee_egp", 0))
    vat = v * (referral + closing + ship)
    extra = float(cfg.get("extra_cost_egp", 0))
    net = price - referral - closing - ship - vat - extra - cost
    return PriceBreakdown(
        cost=cost, price=price, referral_fee=round(referral, 2), closing_fee=closing,
        shipping_fee=ship, vat_on_fees=round(vat, 2), extra_cost=extra,
        net_profit=round(net, 2), profit_pct_on_cost=(net / cost if cost else 0.0), referral_pct=r,
    )


def _round_up_to_ending(x: float, ending: int | None) -> float:
    if ending is None:
        return math.ceil(x)
    base = math.floor(x / 10) * 10 + ending
    return float(base if base >= x else base + 10)


def calculate_price(cost: float, cfg: dict, category: str | None = None) -> PriceBreakdown:
    if cost <= 0:
        raise ValueError("الكوست لازم يكون أكبر من صفر")
    r = _referral_pct(cfg, category)
    v = float(cfg.get("vat_on_fees_pct", 0))
    target = max(cost * float(cfg["profit_pct"]), float(cfg.get("min_profit_egp", 0)))
    fixed = float(cfg.get("closing_fee_egp", 0)) + float(cfg.get("easy_ship_fee_egp", 0))
    numerator = cost + target + float(cfg.get("extra_cost_egp", 0)) + (1 + v) * fixed
    denom = 1 - r * (1 + v)
    if denom <= 0:
        raise ValueError("نسبة العمولة غلط في الإعدادات")
    price = numerator / denom
    # لو العمولة الدنيا أكبر من النسبة، احسب بيها
    rmin = float(cfg.get("referral_min_egp", 0))
    if r * price < rmin:
        price = numerator + (1 + v) * rmin

    price = _round_up_to_ending(price, cfg.get("round_to_ending"))
    bd = breakdown_for_price(price, cost, cfg, category)
    # ضمان: الربح بعد التقريب لازم يكون ≥ المطلوب
    while bd.net_profit + 0.005 < target:
        price += 10 if cfg.get("round_to_ending") is not None else 1
        bd = breakdown_for_price(price, cost, cfg, category)
    return bd
