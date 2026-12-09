"""Catalog items of a product (pure: ORM rows in, Meta catalog fields out).

One item per live, active variant. ``retailer_id`` is ``<product id>-<variant id>`` (ids never change)
and ``item_group_id`` is the product id: the Meta Tracking plugin sends ``content_ids = [product id]``
with ``content_type = "product_group"``, so ads and pixel events point at the same products.
Prices and stock come from the core rules (discounts, size rows), as on the storefront.
"""

import hashlib
import json
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse

from app.core.size_rows import dict_rows, effective_variant_stock, is_size_key_name, row_label, to_number
from app.services.product_discount import discount_of, discounted_price

TITLE_MAX = 200
DESCRIPTION_MAX = 9999
MAX_ADDITIONAL_IMAGES = 10


@dataclass(frozen=True)
class CatalogContext:
    base_url: str  # public store address, no trailing slash
    currency: str
    store_name: str
    # Signs the source URL of the image converter (the endpoint only serves URLs this plugin issued).
    image_signer: Optional[Callable[[str], str]] = None


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in ("br", "p", "li", "div", "h1", "h2", "h3", "h4", "tr"):
            self.parts.append(" ")


def plain_text(html: Optional[str]) -> str:
    """Text of a product description (Meta wants plain text): tags removed, whitespace collapsed."""
    if not html:
        return ""
    extractor = _TextExtractor()
    try:
        extractor.feed(str(html))
        extractor.close()
    except Exception:
        return " ".join(str(html).split())
    return " ".join("".join(extractor.parts).split())


def absolute_url(url: Any, base_url: str) -> Optional[str]:
    text = str(url or "").strip()
    if text.startswith(("https://", "http://")):
        return text
    if text.startswith("/") and not text.startswith("//"):
        return f"{base_url}{text}"
    return None  # data: URIs, relative paths and empty values are not usable by Meta


def _category_path(category: Any) -> Optional[str]:
    parts: List[str] = []
    seen = set()
    cur = category
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        name = str(getattr(cur, "name", None) or "").strip()
        if name:
            parts.append(name)
        cur = getattr(cur, "parent", None)
    return " > ".join(reversed(parts)) if parts else None
def _money(amount: float, currency: str) -> str:
    return f"{amount:.2f} {currency}"


def _meta_compatible_image_url(url: str, ctx: CatalogContext) -> str:
    """Meta Commerce / WhatsApp rejects WebP images; route them through the plugin's JPEG converter."""
    if urlparse(url).path.lower().endswith(".webp"):
        link = f"{ctx.base_url}/api/v1/plugins/meta_catalog/image?src={quote(url, safe='')}"
        return f"{link}&sig={ctx.image_signer(url)}" if ctx.image_signer else link
    return url


def _images(product: Any, variant: Any, ctx: CatalogContext) -> List[str]:
    base_url = ctx.base_url
    variant_candidates = [getattr(variant, "image_url", None), *(getattr(variant, "images", None) or [])]
    product_candidates = [getattr(product, "image_url", None), *(getattr(product, "images", None) or [])]
    urls: List[str] = []
    for candidate in variant_candidates:
        url = absolute_url(candidate, base_url)
        if url:
            url = _meta_compatible_image_url(url, ctx)
            if url not in urls:
                urls.append(url)
    if urls:
        return urls
    for candidate in product_candidates:
        url = absolute_url(candidate, base_url)
        if url:
            url = _meta_compatible_image_url(url, ctx)
            if url not in urls:
                urls.append(url)
    return urls


def is_listed(product: Any) -> bool:
    return product is not None and bool(getattr(product, "is_active", False)) and getattr(product, "archived_at", None) is None


def _variant_sizes(variant: Any) -> List[Tuple[str, int]]:
    """Return ``[(size_label, stock), ...]`` from the variant's size rows, or ``[]`` if none."""
    fallback_stock = max(int(getattr(variant, "stock", 0) or 0), 0)
    for kv in (getattr(variant, "key_values", None) or []):
        key_def = getattr(kv, "key_def", None)
        if key_def is not None and is_size_key_name(key_def.name):
            rows = dict_rows(kv.value)
            result: List[Tuple[str, int]] = []
            for row in rows:
                label = row_label(row)
                if not label:
                    continue
                row_stock = to_number(row.get("stock"))
                stock = max(int(row_stock), 0) if row_stock is not None else fallback_stock
                result.append((label, stock))
            if result:
                return result
    return []


def _build_item(
    product: Any,
    variant: Any,
    ctx: CatalogContext,
    *,
    retailer_id: str,
    title: str,
    stock: int,
    price: float,
    sale: float,
    currency: str,
    description: str,
    brand: str,
    category: Optional[str],
    images: List[str],
    several: bool,
    size: Optional[str] = None,
) -> Dict[str, Any]:
    group_id = f"{product.id}-{variant.id}" if (several and variant.name) else str(product.id)
    item: Dict[str, Any] = {
        "id": retailer_id[:100],
        "item_group_id": group_id,
        "title": title[:TITLE_MAX],
        "description": description,
        "availability": "in stock" if stock > 0 else "out of stock",
        "visibility": "published" if stock > 0 else "hidden",
        "condition": "new",
        "price": _money(price, currency),
        "link": f"{ctx.base_url}/catalog/{product.id}?variant={variant.id}",
        "image_link": images[0],
        "brand": brand[:100],
        "inventory": stock,
    }
    if sale < price:
        item["sale_price"] = _money(sale, currency)
    item["additional_image_link"] = images[1:1 + MAX_ADDITIONAL_IMAGES]
    if category:
        item["product_type"] = category[:750]
    if size:
        item["size"] = size[:100]
    if several and variant.name:
        item["custom_label_0"] = variant.name[:100]
        if size:
            item["color"] = variant.name[:100]
    return item


def build_items(product: Any, ctx: CatalogContext) -> Dict[str, Dict[str, Any]]:
    """``{retailer_id: item fields}`` the catalog should hold for ``product`` (empty when it is not listed)."""
    if not is_listed(product):
        return {}
    variants = [v for v in (getattr(product, "variants", None) or []) if getattr(v, "is_active", True)]
    several = len(variants) > 1
    description = plain_text(getattr(product, "description", None))[:DESCRIPTION_MAX] or product.name
    brand = getattr(getattr(product, "brand", None), "name", None) or ctx.store_name or "ZenShop"
    category = _category_path(getattr(product, "category", None))
    currency = (ctx.currency or "EUR").upper()

    items: Dict[str, Dict[str, Any]] = {}
    for variant in variants:
        images = _images(product, variant, ctx)
        if not images:
            continue  # Meta rejects items without an image
        price = float(getattr(variant, "price", None) or product.price or 0.0)
        if price <= 0:
            continue
        sale = discounted_price(price, discount_of(product, variant))
        sizes = _variant_sizes(variant)
        if sizes:
            for size_label, stock in sizes:
                retailer_id = f"{product.id}-{variant.id}-{size_label}"
                base_title = f"{product.name} - {variant.name}" if several and variant.name else product.name
                title = f"{base_title} ({size_label})"
                items[retailer_id[:100]] = _build_item(
                    product, variant, ctx,
                    retailer_id=retailer_id, title=title, stock=stock,
                    price=price, sale=sale, currency=currency,
                    description=description, brand=brand, category=category,
                    images=images, several=several, size=size_label,
                )
        else:
            stock = max(int(effective_variant_stock(variant)), 0)
            retailer_id = f"{product.id}-{variant.id}"
            title = f"{product.name} - {variant.name}" if several and variant.name else product.name
            items[retailer_id] = _build_item(
                product, variant, ctx,
                retailer_id=retailer_id, title=title, stock=stock,
                price=price, sale=sale, currency=currency,
                description=description, brand=brand, category=category,
                images=images, several=several,
            )
    return items


def content_hash(item: Dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(item, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
