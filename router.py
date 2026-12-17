"""HTTP adapter of the Meta Catalog plugin, mounted under /api/v1/plugins/meta_catalog."""

from datetime import datetime, timezone
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import unquote, urlparse

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.core.permissions import require_permission
from app.db.session import get_db
from app.repositories.settings import SettingsRepository
from app.plugins.meta_catalog import runtime
from app.plugins.meta_catalog.config import COLLECTION_CATEGORY_IDS_KEY, MetaCatalogConfig
from app.plugins.meta_catalog.core_adapter import (
    category_tree,
    feed_key,
    feed_key_matches,
    image_signature_matches,
    normalize_collection_ids,
    public_base_url,
)
from app.plugins.meta_catalog.feed import FeedExporter
from app.plugins.meta_catalog.image_fetch import ImageRejected, fetch_remote_image, to_jpeg
from app.plugins.meta_catalog.repository import BatchRepository, CatalogItemRepository, SyncQueueRepository

logger = logging.getLogger(__name__)

API_PREFIX = "/api/v1/plugins/meta_catalog"
MANAGE_PERMISSION = "meta_catalog:manage"

router = APIRouter(prefix="/meta_catalog", tags=["Plugin: Meta Catalog"])


def get_catalog_config(db: Session = Depends(get_db)) -> MetaCatalogConfig:
    store = SettingsRepository(db).get_settings(1)
    return MetaCatalogConfig.from_settings(getattr(store, "extra_settings", None) or {})


def feed_url() -> str:
    return f"{public_base_url()}{API_PREFIX}/feed.csv?key={feed_key()}"


def _iso_utc(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.isoformat() + "Z"


@router.get("/feed.csv")
def catalog_feed(key: Optional[str] = Query(None, max_length=128)) -> Response:
    """Scheduled feed for Commerce Manager. The key keeps it from being crawled (the data itself is public)."""
    if not feed_key_matches(key):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found.")
    return Response(
        content=FeedExporter(runtime.gateway()).csv(),
        media_type="text/csv; charset=utf-8",
        headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"},
    )


def _local_static_file(url_path: str) -> Optional[Path]:
    """File behind a ``/static/...`` URL, mirroring ZenShop's mounts (uploads live outside ``app/static``)."""
    import app as app_package

    app_dir = Path(app_package.__file__).resolve().parent
    rel = unquote(url_path[len("/static/"):])
    if rel.startswith("uploads/"):
        root, rel = app_dir.parent / "static" / "uploads", rel[len("uploads/"):]
    else:
        root = app_dir / "static"
    target = (root / rel).resolve()
    return target if target.is_relative_to(root.resolve()) and target.is_file() else None


def _load_image_bytes(src: str) -> bytes:
    parsed = urlparse(src)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ImageRejected("invalid image URL")
    base = public_base_url().rstrip("/")
    if src.startswith(f"{base}/static/"):
        local = _local_static_file(parsed.path)
        if local is not None:
            return local.read_bytes()
    return fetch_remote_image(src)


@router.get("/image")
def catalog_image(src: str = Query(..., max_length=2048), sig: str = Query("", max_length=128)) -> Response:
    """Convert WebP product images to JPEG on the fly for Meta Commerce / WhatsApp compatibility.

    Public, but only for source URLs this plugin signed in its own feed: it is not an open image proxy.
    """
    if not image_signature_matches(src, sig):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found.")
    try:
        jpeg = to_jpeg(_load_image_bytes(src))
    except ImageRejected as exc:
        logger.warning("Meta Catalog image refused (%s): %s", src[:200], exc)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Image conversion failed.") from exc
    return Response(
        content=jpeg,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@router.get("/admin/summary", dependencies=[Depends(require_permission(MANAGE_PERMISSION))])
def admin_summary(config: MetaCatalogConfig = Depends(get_catalog_config), db: Session = Depends(get_db)) -> Dict[str, Any]:
    items, queue = CatalogItemRepository(db), SyncQueueRepository(db)
    return {
        "api_ready": config.api_ready,
        "feed_url": feed_url(),
        "items": items.count(),
        "queued": queue.pending_count(),
        "queue_errors": [
            {"product_id": r.product_id, "attempts": r.attempts, "error": r.last_error, "next_attempt_at": _iso_utc(r.next_attempt_at)}
            for r in queue.failing()
        ],
        "item_errors": [{"retailer_id": r.retailer_id, "product_id": r.product_id, "error": r.last_error} for r in items.with_errors()],
        "batches": [
            {"handle": b.handle, "status": b.status, "requests": b.requests, "errors": b.errors_count,
             "created_at": _iso_utc(b.created_at), "checked_at": _iso_utc(b.checked_at)}
            for b in BatchRepository(db).recent()
        ],
        "categories": category_tree(db),
        "collection_category_ids": list(config.collection_category_ids),
    }


@router.post("/admin/collections", dependencies=[Depends(require_permission(MANAGE_PERMISSION))])
def admin_collections(
    payload: Dict[str, Any] = Body(...),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Save selected categories for Meta Product Sets (Collections) and sync missing ones."""
    categories = category_tree(db)
    raw_ids = payload.get("category_ids") or []
    normalized = normalize_collection_ids(categories, [int(x) for x in raw_ids if str(x).isdigit()])
    store = SettingsRepository(db).get_settings(1)
    extra = dict(getattr(store, "extra_settings", None) or {})
    extra[COLLECTION_CATEGORY_IDS_KEY] = normalized
    store.extra_settings = extra
    db.commit()
    config = MetaCatalogConfig.from_settings(extra)
    result = runtime.synchronizer().sync_collections() if config.api_ready else {"created": 0, "deleted": 0, "errors": []}
    return {"collection_category_ids": normalized, **result}


@router.post("/admin/sync-all", dependencies=[Depends(require_permission(MANAGE_PERMISSION))])
def admin_sync_all(config: MetaCatalogConfig = Depends(get_catalog_config)) -> Dict[str, int]:
    if not config.api_ready:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Set the catalog ID and the access token first.")
    return {"queued": runtime.requester().everything(force=True)}


@router.post("/admin/run", dependencies=[Depends(require_permission(MANAGE_PERMISSION))])
def admin_run() -> Dict[str, Any]:
    """Drain due items synchronously so manual Sync All + Run processes the full queue."""
    synchronizer = runtime.synchronizer()
    total = {"products": 0, "upserts": 0, "deletes": 0, "failed": 0, "error": None}
    for _ in range(50):
        stats = synchronizer.run()
        if stats is None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Set the catalog ID and the access token first.")
        total["products"] += stats.products
        total["upserts"] += stats.upserts
        total["deletes"] += stats.deletes
        total["failed"] += stats.failed
        if stats.error:
            total["error"] = stats.error
            break
        if stats.products == 0:
            break
    return total
