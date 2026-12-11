"""الرفع على أمازون عن طريق SP-API الرسمي (Listings Items API 2021-08-01).

- بيرفع الصور على S3 عشان أمازون محتاج روابط عامة للصور
- بيعمل فحص تجريبي VALIDATION_PREVIEW الأول، ولو فيه مشاكل بيرجعها من غير ما ينشر
- بعد الموافقة بيعمل النشر الحقيقي
"""
from __future__ import annotations

import os
import time
import uuid
from pathlib import Path

import boto3
import requests

LWA_URL = "https://api.amazon.com/auth/o2/token"
PUBLIC_DIR = Path(__file__).parent / "data" / "public"


class AmazonError(Exception):
    pass


class SPAPI:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.endpoint = cfg["region_endpoint"].rstrip("/")
        self.mp = cfg["marketplace_id"]
        self.seller_id = os.environ["AMAZON_SELLER_ID"]
        self._token = None
        self._token_exp = 0.0
        # لو مفيش S3 الصور بتتخزن على السيرفر نفسه وتتعرض على PUBLIC_BASE_URL (مجاني)
        self.bucket = os.environ.get("S3_BUCKET", "").strip()
        self.s3_region = os.environ.get("AWS_REGION", "eu-central-1")
        self.s3 = boto3.client("s3", region_name=self.s3_region) if self.bucket else None

    # ---------- auth ----------
    def _access_token(self) -> str:
        if self._token and time.time() < self._token_exp - 60:
            return self._token
        r = requests.post(LWA_URL, data={
            "grant_type": "refresh_token",
            "refresh_token": os.environ["LWA_REFRESH_TOKEN"],
            "client_id": os.environ["LWA_CLIENT_ID"],
            "client_secret": os.environ["LWA_CLIENT_SECRET"],
        }, timeout=30)
        if r.status_code != 200:
            raise AmazonError(f"فشل تسجيل الدخول لأمازون: {r.text[:300]}")
        j = r.json()
        self._token, self._token_exp = j["access_token"], time.time() + j["expires_in"]
        return self._token

    def _req(self, method: str, path: str, **kw) -> dict:
        for attempt in range(5):
            r = requests.request(method, self.endpoint + path, headers={
                "x-amz-access-token": self._access_token(),
                "content-type": "application/json", "accept": "application/json",
            }, timeout=60, **kw)
            if r.status_code == 429:  # rate limit
                time.sleep(2 ** attempt)
                continue
            if r.status_code >= 400:
                raise AmazonError(f"{r.status_code}: {r.text[:800]}")
            return r.json() if r.text else {}
        raise AmazonError("أمازون رافض الطلبات حالياً (rate limit) — جرّب بعد شوية")

    # ---------- images ----------
    def upload_images(self, sku: str, images: list[tuple[str, bytes]]) -> list[str]:
        urls = []
        for i, (name, data) in enumerate(images):
            key = f"listings/{sku}/{i:02d}-{name}-{uuid.uuid4().hex[:6]}.jpg"
            if self.s3:
                self.s3.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType="image/jpeg")
                urls.append(f"https://{self.bucket}.s3.{self.s3_region}.amazonaws.com/{key}")
            else:
                path = PUBLIC_DIR / key
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                urls.append(f"{os.environ['PUBLIC_BASE_URL'].rstrip('/')}/{key}")
        return urls

    # ---------- product types ----------
    def resolve_product_type(self, guess: str, keywords: str) -> str:
        try:
            j = self._req("GET", "/definitions/2020-09-01/productTypes",
                          params={"marketplaceIds": self.mp, "keywords": keywords[:100]})
            names = [p["name"] for p in j.get("productTypes", [])]
        except AmazonError:
            names = []
        if guess in names or not names:
            return guess or "PRODUCT"
        return names[0]

    # ---------- listing ----------
    def build_attributes(self, listing, price: float, image_urls: list[str]) -> dict:
        c, mp = self.cfg, self.mp
        en, ar = c["language_tag_en"], c["language_tag_ar"]

        def txt(v_en, v_ar):
            out = []
            if v_en:
                out.append({"value": v_en, "language_tag": en, "marketplace_id": mp})
            if v_ar:
                out.append({"value": v_ar, "language_tag": ar, "marketplace_id": mp})
            return out

        attrs = {
            "item_name": txt(listing.title_en, listing.title_ar),
            "brand": txt(c["brand"], c["brand"]),
            "manufacturer": txt(c["manufacturer"], c["manufacturer"]),
            "product_description": txt(listing.description_en, listing.description_ar),
            "bullet_point": (
                [{"value": b, "language_tag": en, "marketplace_id": mp} for b in listing.bullets_en]
                + [{"value": b, "language_tag": ar, "marketplace_id": mp} for b in listing.bullets_ar]
            ),
            "generic_keyword": txt(listing.search_terms_en, listing.search_terms_ar),
            "condition_type": [{"value": c["condition"], "marketplace_id": mp}],
            "country_of_origin": [{"value": c["country_of_origin"], "marketplace_id": mp}],
            "purchasable_offer": [{
                "marketplace_id": mp, "currency": "EGP",
                "our_price": [{"schedule": [{"value_with_tax": float(price)}]}],
            }],
            "fulfillment_availability": [{
                "fulfillment_channel_code": "DEFAULT",
                "quantity": int(c["default_quantity"]),
                "lead_time_to_ship_max_days": int(c["handling_days"]),
            }],
            "main_product_image_locator": [{"media_location": image_urls[0], "marketplace_id": mp}],
        }
        for i, url in enumerate(image_urls[1:9], start=1):
            attrs[f"other_product_image_locator_{i}"] = [{"media_location": url, "marketplace_id": mp}]
        if c.get("gtin_exempt"):
            attrs["supplier_declared_has_product_identifier_exemption"] = [{"value": True, "marketplace_id": mp}]
        if listing.color:
            attrs["color"] = txt(listing.color, None)
        if listing.material:
            attrs["material"] = txt(listing.material, None)
        if listing.included_components:
            attrs["included_components"] = txt(listing.included_components, None)
        return attrs

    # ---------- البحث عن المنتج في كتالوج أمازون ----------
    def search_catalog(self, keywords: str, limit: int = 5) -> list[dict]:
        j = self._req("GET", "/catalog/2022-04-01/items", params={
            "marketplaceIds": self.mp, "keywords": keywords[:200],
            "includedData": "summaries,images,productTypes", "pageSize": limit,
        })
        out = []
        for it in j.get("items", []):
            summ = next((x for x in it.get("summaries", []) if x.get("marketplaceId") == self.mp), {})
            imgs = next((x.get("images", []) for x in it.get("images", []) if x.get("marketplaceId") == self.mp), [])
            main = next((i["link"] for i in imgs if i.get("variant") == "MAIN"), imgs[0]["link"] if imgs else None)
            ptype = next((x.get("productType") for x in it.get("productTypes", []) if x.get("marketplaceId") == self.mp), None)
            out.append({"asin": it["asin"], "title": summ.get("itemName", ""), "brand": summ.get("brand", ""),
                        "image": main, "product_type": ptype})
        return out

    def get_catalog_item(self, asin: str) -> dict:
        j = self._req("GET", f"/catalog/2022-04-01/items/{asin}",
                      params={"marketplaceIds": self.mp, "includedData": "summaries,productTypes"})
        ptype = next((x.get("productType") for x in j.get("productTypes", []) if x.get("marketplaceId") == self.mp), None)
        summ = next((x for x in j.get("summaries", []) if x.get("marketplaceId") == self.mp), {})
        return {"asin": asin, "title": summ.get("itemName", ""), "product_type": ptype}

    def build_offer_attributes(self, asin: str, price: float) -> dict:
        """عرض على ASIN موجود: السعر والكمية والحالة بس — المحتوى والصور بتوع صفحة أمازون."""
        c, mp = self.cfg, self.mp
        return {
            "merchant_suggested_asin": [{"value": asin, "marketplace_id": mp}],
            "condition_type": [{"value": c["condition"], "marketplace_id": mp}],
            "purchasable_offer": [{
                "marketplace_id": mp, "currency": "EGP",
                "our_price": [{"schedule": [{"value_with_tax": float(price)}]}],
            }],
            "fulfillment_availability": [{
                "fulfillment_channel_code": "DEFAULT",
                "quantity": int(c["default_quantity"]),
                "lead_time_to_ship_max_days": int(c["handling_days"]),
            }],
        }

    def put_listing(self, sku: str, product_type: str, attributes: dict, validate_only: bool,
                    requirements: str = "LISTING") -> dict:
        params = {"marketplaceIds": self.mp, "includedData": "issues"}
        if validate_only:
            params["mode"] = "VALIDATION_PREVIEW"
        return self._req("PUT", f"/listings/2021-08-01/items/{self.seller_id}/{sku}", params=params,
                         json={"productType": product_type, "requirements": requirements, "attributes": attributes})

    def get_listing(self, sku: str) -> dict:
        return self._req("GET", f"/listings/2021-08-01/items/{self.seller_id}/{sku}",
                         params={"marketplaceIds": self.mp, "includedData": "summaries,issues"})


def errors_of(resp: dict) -> list[str]:
    return [f"{i.get('code')}: {i.get('message')}" + (f" ({', '.join(i.get('attributeNames', []))})" if i.get("attributeNames") else "")
            for i in resp.get("issues", []) if i.get("severity") == "ERROR"]


def warnings_of(resp: dict) -> list[str]:
    return [f"{i.get('code')}: {i.get('message')}" for i in resp.get("issues", []) if i.get("severity") == "WARNING"]
