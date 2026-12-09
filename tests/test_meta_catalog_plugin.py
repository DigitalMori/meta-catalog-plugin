"""Meta Catalog plugin: item mapping, feed, Batch API client, incremental sync and HTTP endpoints.

Run from a ZenShop checkout (it needs ZenShop's conftest and database fixtures):
install the plugin as app/plugins/meta_catalog, copy this file into ZenShop/tests/ and run pytest.
"""

import csv
import io
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import httpx
import pytest
from starlette.testclient import TestClient

from app.core.events import event_bus
from app.core.uow import SqlAlchemyUnitOfWork
from app.main import app
from app.plugins.meta_catalog import runtime
from app.plugins.meta_catalog.catalog_client import BatchStatus, CatalogApiError, CatalogBatchClient
from app.plugins.meta_catalog.config import ACCESS_TOKEN_KEY, API_SYNC_KEY, CATALOG_ID_KEY, MetaCatalogConfig
from app.plugins.meta_catalog.core_adapter import feed_key
from app.plugins.meta_catalog.feed import render_csv
from app.plugins.meta_catalog.item_builder import CatalogContext, absolute_url, build_items, content_hash, plain_text
from app.plugins.meta_catalog.models import (
    MetaCatalogBatchORM,
    MetaCatalogItemORM,
    MetaCatalogQueueORM,
    MetaCatalogStateORM,
)
from app.plugins.meta_catalog.plugin import MetaCatalogPlugin
from app.plugins.meta_catalog.repository import SyncQueueRepository
from app.plugins.meta_catalog.sync import FULL_SYNC_KEY, CatalogSynchronizer
from app.plugins.meta_catalog.worker import BATCH_SIZE, BackgroundSync
from tests.conftest import ADMIN_HEADERS, TestingSessionLocal

CATALOG_ID = "987654321012"
TOKEN = "EAAB-catalog-token"
API = "/api/v1/plugins/meta_catalog"
CTX = CatalogContext(base_url="https://shop.example", currency="eur", store_name="Zen Store")
CONFIG = MetaCatalogConfig(catalog_id=CATALOG_ID, access_token=TOKEN)


def _variant(id, name="Black", price=None, stock=3, image_url=None, images=None, active=True, discount=None):
    return SimpleNamespace(id=id, name=name, price=price, stock=stock, image_url=image_url, images=images,
                           is_active=active, key_values=[], discount_value=discount, discount_type=None)


def _product(id=10, variants=None, **overrides):
    data = dict(
        id=id, name="Desk Lamp", description="<p>Warm <b>LED</b> light</p><ul><li>USB</li></ul>", price=40.0,
        is_active=True, archived_at=None, image_url="/static/uploads/lamp.webp", images=["/static/uploads/lamp-2.webp"],
        brand=SimpleNamespace(name="Lumo"), category=SimpleNamespace(name="Lighting"),
        discount_value=None, discount_type=None,
        variants=variants if variants is not None else [_variant(1)],
    )
    data.update(overrides)
    return SimpleNamespace(**data)


# ---------- item mapping ----------

def test_single_variant_item():
    items = build_items(_product(), CTX)
    assert list(items) == ["10-1"]
    item = items["10-1"]
    assert item["item_group_id"] == "10" and item["title"] == "Desk Lamp"
    assert item["description"] == "Warm LED light USB"
    assert item["price"] == "40.00 EUR" and "sale_price" not in item
    assert item["availability"] == "in stock" and item["inventory"] == 3 and item["condition"] == "new"
    assert item["link"] == "https://shop.example/catalog/10?variant=1"
    assert item["image_link"] == "https://shop.example/api/v1/plugins/meta_catalog/image?src=https%3A%2F%2Fshop.example%2Fstatic%2Fuploads%2Flamp.webp"
    assert item["additional_image_link"] == ["https://shop.example/api/v1/plugins/meta_catalog/image?src=https%3A%2F%2Fshop.example%2Fstatic%2Fuploads%2Flamp-2.webp"]
    assert item["brand"] == "Lumo" and item["product_type"] == "Lighting"


def test_variants_prices_discounts_and_stock():
    product = _product(discount_value=10, variants=[
        _variant(1, "Black", stock=0, image_url="https://cdn.example/black.jpg"),
        _variant(2, "White", price=50.0, discount=0),  # 0 at variant level: no discount here
        _variant(3, "Red", active=False),
    ])
    items = build_items(product, CTX)
    assert set(items) == {"10-1", "10-2"}
    black, white = items["10-1"], items["10-2"]
    assert black["title"] == "Desk Lamp - Black" and black["custom_label_0"] == "Black"
    assert black["availability"] == "out of stock" and black["image_link"] == "https://cdn.example/black.jpg"
    assert black["sale_price"] == "36.00 EUR"  # product discount of 10%
    assert white["price"] == "50.00 EUR" and "sale_price" not in white


def test_unlisted_products_and_items_without_image_are_left_out():
    assert build_items(None, CTX) == {}
    assert build_items(_product(is_active=False), CTX) == {}
    assert build_items(_product(archived_at=datetime.now()), CTX) == {}
    assert build_items(_product(image_url=None, images=["data:image/png;base64,xx"]), CTX) == {}


def test_brand_falls_back_to_the_store_name():
    assert build_items(_product(brand=None), CTX)["10-1"]["brand"] == "Zen Store"


def test_helpers():
    assert plain_text(None) == "" and plain_text("a<br>b &amp; c") == "a b & c"
    assert absolute_url("//evil.example/x.png", "https://s") is None
    assert absolute_url("relative.png", "https://s") is None
    assert absolute_url("http://cdn/x.png", "https://s") == "http://cdn/x.png"
    item = build_items(_product(), CTX)["10-1"]
    assert content_hash(item) == content_hash(json.loads(json.dumps(item)))


def test_feed_csv_and_formula_injection():
    item = dict(build_items(_product(), CTX)["10-1"], title="=HYPERLINK(\"x\")")
    rows = list(csv.reader(io.StringIO(render_csv([item]))))
    header, row = rows[0], rows[1]
    record = dict(zip(header, row))
    assert record["id"] == "10-1" and record["title"].startswith("'=")
    assert record["additional_image_link"] == "https://shop.example/api/v1/plugins/meta_catalog/image?src=https%3A%2F%2Fshop.example%2Fstatic%2Fuploads%2Flamp-2.webp"


# ---------- Batch API client ----------

def _client(handler) -> CatalogBatchClient:
    return CatalogBatchClient(CONFIG, http=httpx.Client(transport=httpx.MockTransport(handler)))


def test_items_batch_request():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"], seen["body"] = str(request.url), json.loads(request.read())
        return httpx.Response(200, json={"handles": ["h1"]})

    assert _client(handler).items_batch([{"method": "DELETE", "data": {"id": "1-1"}}]) == ["h1"]
    assert f"/{CATALOG_ID}/items_batch" in seen["url"]
    assert seen["body"]["item_type"] == "PRODUCT_ITEM" and seen["body"]["allow_upsert"] is True


def test_batch_status_parsing():
    body = {"data": [{"status": "finished", "errors_total_count": 1, "errors": [{"line": 0, "id": "10-1", "message": "Invalid image"}]}]}
    status = _client(lambda r: httpx.Response(200, json=body)).batch_status("h1")
    assert status == BatchStatus("finished", 1, [{"id": "10-1", "message": "Invalid image"}])


@pytest.mark.parametrize("code,body,retryable", [(400, {"error": {"code": 100}}, False), (500, {}, True), (400, {"error": {"code": 4}}, True)])
def test_client_errors(code, body, retryable):
    with pytest.raises(CatalogApiError) as info:
        _client(lambda r: httpx.Response(code, json=body)).items_batch([])
    assert info.value.retryable is retryable and TOKEN not in str(info.value)


# ---------- synchronizer ----------

@pytest.fixture
def clean_tables():
    def wipe():
        with TestingSessionLocal() as db:
            for model in (MetaCatalogQueueORM, MetaCatalogItemORM, MetaCatalogBatchORM, MetaCatalogStateORM):
                db.query(model).delete()
            db.commit()
    wipe()
    yield
    wipe()


class _Gateway:
    def __init__(self, products: Dict[int, Any]):
        self.products = products

    def unit_of_work(self):
        return SqlAlchemyUnitOfWork(session_factory=TestingSessionLocal)

    def enabled(self, uow):
        return True

    def config(self, uow):
        return CONFIG

    def context(self, uow):
        return CTX

    def product(self, uow, product_id):
        return self.products.get(product_id)

    def all_product_ids(self, uow):
        return sorted(self.products)

    def order_product_ids(self, uow, order_id):
        return []


class _FakeCatalog:
    def __init__(self):
        self.calls: List[List[Dict[str, Any]]] = []
        self.error: Optional[CatalogApiError] = None
        self.status = BatchStatus("in_progress")

    def items_batch(self, requests):
        if self.error:
            raise self.error
        self.calls.append(requests)
        return [f"h{len(self.calls)}"]

    def batch_status(self, handle):
        return self.status


def _sync(gateway, fake, now):
    return CatalogSynchronizer(gateway, client_factory=lambda config: fake, clock=lambda: now).run()


def _rows(model):
    with TestingSessionLocal() as db:
        return db.query(model).all()


def test_first_pass_sends_everything_then_only_changes(clean_tables):
    now = datetime.now(timezone.utc)
    gateway, fake = _Gateway({10: _product(variants=[_variant(1), _variant(2, "White")]), 11: _product(id=11, name="Chair")}), _FakeCatalog()

    stats = _sync(gateway, fake, now)  # first run: daily reconciliation queues every product
    assert (stats.products, stats.upserts, stats.deletes) == (2, 3, 0)
    assert {r["data"]["id"] for r in fake.calls[0]} == {"10-1", "10-2", "11-1"}
    assert {r.retailer_id for r in _rows(MetaCatalogItemORM)} == {"10-1", "10-2", "11-1"}
    assert _rows(MetaCatalogQueueORM) == [] and _rows(MetaCatalogBatchORM)[0].handle == "h1"

    # Unchanged product requeued (e.g. an order): nothing is sent.
    with TestingSessionLocal() as db:
        SyncQueueRepository(db).request([10])
        db.commit()
    assert _sync(gateway, fake, now + timedelta(minutes=1)).upserts == 0 and len(fake.calls) == 1

    # A variant goes away and the price changes: one update, one delete.
    gateway.products[10] = _product(price=45.0, variants=[_variant(1)])
    with TestingSessionLocal() as db:
        SyncQueueRepository(db).request([10])
        db.commit()
    stats = _sync(gateway, fake, now + timedelta(minutes=2))
    assert (stats.upserts, stats.deletes) == (1, 1)
    assert {(r["method"], r["data"]["id"]) for r in fake.calls[-1]} == {("UPDATE", "10-1"), ("DELETE", "10-2")}

    # Product deleted from the shop: its items are removed from the catalog.
    del gateway.products[11]
    with TestingSessionLocal() as db:
        SyncQueueRepository(db).request([11])
        db.commit()
    assert _sync(gateway, fake, now + timedelta(minutes=3)).deletes == 1
    assert {r.retailer_id for r in _rows(MetaCatalogItemORM)} == {"10-1"}


def test_daily_reconciliation_runs_once_a_day(clean_tables):
    now = datetime.now(timezone.utc)
    gateway, fake = _Gateway({10: _product()}), _FakeCatalog()
    _sync(gateway, fake, now)
    assert _sync(gateway, fake, now + timedelta(hours=1)).products == 0
    assert _sync(gateway, fake, now + timedelta(hours=25)).products == 1
    with TestingSessionLocal() as db:
        assert db.get(MetaCatalogStateORM, FULL_SYNC_KEY) is not None


def test_failed_calls_are_retried_later_without_losing_changes(clean_tables):
    now = datetime.now(timezone.utc)
    gateway, fake = _Gateway({10: _product()}), _FakeCatalog()
    fake.error = CatalogApiError("busy", retryable=True)
    stats = _sync(gateway, fake, now)
    assert stats.failed and _rows(MetaCatalogItemORM) == []
    queued = _rows(MetaCatalogQueueORM)[0]
    assert queued.status == "pending" and queued.attempts == 1 and queued.last_error == "busy"

    fake.error = None
    assert _sync(gateway, fake, now + timedelta(seconds=30)).products == 0  # backoff
    assert _sync(gateway, fake, now + timedelta(minutes=2)).upserts == 1


def test_items_rejected_by_meta_are_flagged_and_resent(clean_tables):
    now = datetime.now(timezone.utc)
    gateway, fake = _Gateway({10: _product()}), _FakeCatalog()
    _sync(gateway, fake, now)
    fake.status = BatchStatus("finished", 1, [{"id": "10-1", "message": "Image too small"}])
    _sync(gateway, fake, now + timedelta(minutes=1))
    item = _rows(MetaCatalogItemORM)[0]
    assert item.last_error == "Image too small" and item.content_hash == ""
    assert _rows(MetaCatalogBatchORM)[0].status == "finished"

    with TestingSessionLocal() as db:
        SyncQueueRepository(db).request([10])
        db.commit()
    assert _sync(gateway, fake, now + timedelta(minutes=2)).upserts == 1  # resent after the fix


def test_worker_drains_full_batches_and_survives_errors():
    calls = []

    def run(limit):
        calls.append(limit)
        if len(calls) == 3:
            raise RuntimeError("db down")
        return SimpleNamespace(products=BATCH_SIZE, failed=False)

    BackgroundSync(run).run_once()
    assert len(calls) == 3


# ---------- triggers on the real application ----------

def _set_extra(values: Dict[str, Any]) -> None:
    from app.controllers.settings import SettingsController

    with TestingSessionLocal() as db:
        s = SettingsController(db=db).get_or_create_settings()
        extra = dict(s.extra_settings or {})
        for key, value in values.items():
            if value is None:
                extra.pop(key, None)
            else:
                extra[key] = value
        s.extra_settings = extra
        db.commit()


@pytest.fixture
def configured(monkeypatch, clean_tables):
    _set_extra({CATALOG_ID_KEY: CATALOG_ID, ACCESS_TOKEN_KEY: TOKEN})
    kicks: List[int] = []
    monkeypatch.setattr(runtime, "request_sync", lambda: kicks.append(1))
    yield kicks
    _set_extra({CATALOG_ID_KEY: None, ACCESS_TOKEN_KEY: None, API_SYNC_KEY: None})


def _queued_ids() -> List[int]:
    return sorted(r.product_id for r in _rows(MetaCatalogQueueORM))


def test_product_events_queue_the_product(configured):
    plugin = MetaCatalogPlugin()
    configured.clear()  # a configured catalog also starts syncing when the plugin is loaded
    plugin.on_product_update(SimpleNamespace(id=1), session=None)
    plugin.on_product_delete(2, session=None)
    plugin.on_product_update(SimpleNamespace(id=1), session=None)  # coalesced
    assert _queued_ids() == [1, 2] and len(configured) == 3


def test_orders_queue_their_products(configured):
    from app.db.models import OrderItemORM, OrderORM, UserORM

    with TestingSessionLocal() as db:
        user = db.query(UserORM).first()
        order = OrderORM(order_number="ORD-MC-1", user_id=user.id, total_amount=10.0, shipping_address="x")
        db.add(order)
        db.flush()
        db.add(OrderItemORM(order_id=order.id, product_id=1, product_name="Thing", unit_price=10.0, quantity=1, total_price=10.0))
        db.commit()
        order_id = order.id
    event_bus.publish("order.status_changed", order_id=order_id, old_status="pending", new_status="cancelled")
    assert _queued_ids() == [1]


def test_nothing_is_queued_while_the_api_is_off(configured):
    _set_extra({API_SYNC_KEY: False})
    plugin = MetaCatalogPlugin()
    plugin.on_product_update(SimpleNamespace(id=1), session=None)
    assert _queued_ids() == [] and configured == []


def test_feed_requires_its_key(configured):
    http = TestClient(app)
    assert http.get(f"{API}/feed.csv").status_code == 404
    assert http.get(f"{API}/feed.csv", params={"key": "0" * 32}).status_code == 404
    response = http.get(f"{API}/feed.csv", params={"key": feed_key()})
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/csv")
    assert response.text.splitlines()[0].startswith("id,item_group_id,title")


def test_admin_endpoints(configured, monkeypatch):
    http = TestClient(app)
    assert http.get(f"{API}/admin/summary").status_code in (401, 403)
    summary = http.get(f"{API}/admin/summary", headers=ADMIN_HEADERS).json()
    assert summary["api_ready"] is True and summary["feed_url"].endswith(f"key={feed_key()}")
    assert TOKEN not in json.dumps(summary)

    assert http.post(f"{API}/admin/sync-all", headers=ADMIN_HEADERS).json()["queued"] >= 1
    sent: List[Any] = []
    monkeypatch.setattr(CatalogBatchClient, "items_batch", lambda self, requests: sent.append(requests) or ["h-admin"])
    monkeypatch.setattr(CatalogBatchClient, "batch_status", lambda self, handle: BatchStatus("in_progress"))
    result = http.post(f"{API}/admin/run", headers=ADMIN_HEADERS).json()
    assert result["failed"] is False and result["products"] >= 1

    _set_extra({CATALOG_ID_KEY: None})
    assert http.post(f"{API}/admin/sync-all", headers=ADMIN_HEADERS).status_code == 409


def test_backoffice_page_renders(configured):
    page = TestClient(app).get("/backoffice/plugins/meta_catalog/catalog", headers=ADMIN_HEADERS)
    assert page.status_code == 200 and "metaCatalogAdmin" in page.text


def test_subscription_is_idempotent():
    MetaCatalogPlugin()
    MetaCatalogPlugin()
    for name in ("order.created", "order.status_changed"):
        assert event_bus._subscribers.get(name, []).count(runtime.requester().order) == 1


# ---- image converter: signed URLs only, no SSRF, bounded ------------------------------------------------------

from app.plugins.meta_catalog.core_adapter import image_signature
from app.plugins.meta_catalog.image_fetch import (
    MAX_IMAGE_BYTES, ImageRejected, assert_public_http_url, fetch_remote_image, to_jpeg,
)


def _png(size=(4, 4)) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", size, (200, 10, 10)).save(out, format="PNG")
    return out.getvalue()


def test_image_urls_are_signed_by_the_plugin():
    ctx = CatalogContext(base_url="https://shop.example", currency="eur", store_name="Zen Store", image_signer=image_signature)
    link = build_items(_product(), ctx)["10-1"]["image_link"]
    src = "https://shop.example/static/uploads/lamp.webp"
    assert link.endswith(f"&sig={image_signature(src)}")


def test_image_endpoint_refuses_unsigned_and_forged_sources():
    client = TestClient(app)
    src = "http://169.254.169.254/latest/meta-data/"
    assert client.get("/api/v1/plugins/meta_catalog/image", params={"src": src}).status_code == 404
    assert client.get("/api/v1/plugins/meta_catalog/image", params={"src": src, "sig": "0" * 32}).status_code == 404
    assert client.get("/api/v1/plugins/meta_catalog/image", params={"src": src, "sig": "é"}).status_code == 404


def test_image_endpoint_does_not_leak_errors_even_when_signed(monkeypatch):
    client = TestClient(app)
    src = "http://127.0.0.1:8000/secret.png"
    response = client.get("/api/v1/plugins/meta_catalog/image", params={"src": src, "sig": image_signature(src)})
    assert response.status_code == 502
    assert response.json()["detail"] == "Image conversion failed."


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/x.png", "http://localhost/x.png", "http://169.254.169.254/x", "http://[::1]/x",
    "ftp://example.com/x.png", "file:///etc/passwd", "https://user:pw@example.com/x.png",
])
def test_non_public_or_non_http_urls_are_rejected(url):
    with pytest.raises(ImageRejected):
        assert_public_http_url(url, resolver=lambda host: ["93.184.216.34"])


def test_host_resolving_to_a_private_address_is_rejected():
    with pytest.raises(ImageRejected):
        assert_public_http_url("https://cdn.example/x.png", resolver=lambda host: ["10.0.0.5"])


def test_remote_fetch_refuses_redirects_and_oversized_bodies():
    public = lambda host: ["93.184.216.34"]
    redirect = httpx.MockTransport(lambda request: httpx.Response(302, headers={"Location": "http://127.0.0.1/"}))
    with pytest.raises(ImageRejected):
        fetch_remote_image("https://cdn.example/x.png", transport=redirect, resolver=public)
    big = httpx.MockTransport(lambda request: httpx.Response(200, content=b"x" * (MAX_IMAGE_BYTES + 1)))
    with pytest.raises(ImageRejected):
        fetch_remote_image("https://cdn.example/x.png", transport=big, resolver=public)
    ok = httpx.MockTransport(lambda request: httpx.Response(200, content=_png()))
    assert fetch_remote_image("https://cdn.example/x.png", transport=ok, resolver=public) == _png()


def test_jpeg_conversion_rejects_garbage_and_decompression_bombs(monkeypatch):
    assert to_jpeg(_png()).startswith(b"\xff\xd8")
    with pytest.raises(ImageRejected):
        to_jpeg(b"not an image")
    import app.plugins.meta_catalog.image_fetch as module

    monkeypatch.setattr(module, "MAX_IMAGE_PIXELS", 10)
    with pytest.raises(ImageRejected):
        to_jpeg(_png((4, 4)))


def test_feed_key_with_non_ascii_is_a_404_not_a_500():
    assert TestClient(app).get("/api/v1/plugins/meta_catalog/feed.csv", params={"key": "é"}).status_code == 404
