"""Scheduled data feed (CSV) with the same items the Batch API sends: Meta can fetch it instead, or as a backup."""

import csv
import io
from typing import Any, Dict, Iterable, List

from app.plugins.meta_catalog.item_builder import build_items

FEED_COLUMNS = (
    "id", "item_group_id", "title", "description", "availability", "condition", "price", "sale_price",
    "link", "image_link", "additional_image_link", "brand", "inventory", "product_type", "custom_label_0",
)
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        value = ",".join(str(v) for v in value)
    text = str(value)
    # Spreadsheet formula injection: the feed may be opened in Excel by the merchant.
    return "'" + text if text.startswith(_FORMULA_PREFIXES) and not text.lstrip("-").replace(".", "", 1).isdigit() else text


class FeedExporter:
    """Every listed item of the shop, built exactly as the Batch API sync builds it."""

    def __init__(self, gateway: Any):
        self._gateway = gateway  # ICatalogGateway

    def csv(self) -> str:
        with self._gateway.unit_of_work() as uow:
            ctx = self._gateway.context(uow)
            items: List[Dict[str, Any]] = []
            for product_id in self._gateway.all_product_ids(uow):
                items.extend(build_items(self._gateway.product(uow, product_id), ctx).values())
                uow.session.expunge_all()  # keep memory flat on large catalogs
        return render_csv(items)


def render_csv(items: Iterable[Dict[str, Any]]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(FEED_COLUMNS)
    for item in items:
        writer.writerow([_cell(item.get(column)) for column in FEED_COLUMNS])
    return out.getvalue()
