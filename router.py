"""HTTP adapter of the Meta Catalog plugin, mounted under /api/v1/plugins/meta_catalog."""

from datetime import datetime, timezone
import io
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse
import urllib.request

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
    normalize_collection_ids,
    public_base_url,
)
from app.plugins.meta_catalog.feed import FeedExporter
from app.plugins.meta_catalog.repository import BatchRepository, CatalogItemRepository, SyncQueueRepository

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


def _load_image_bytes(src: str) -> bytes:
    parsed = urlparse(src)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid image URL.")
    base = public_base_url().rstrip("/")
    if src.startswith(f"{base}/static/"):
        static_root = Path("app/static").resolve()
        rel = parsed.path[len("/static/"):]
        target = (static_root / rel).resolve()
        if target.is_relative_to(static_root) and target.is_file():
            return target.read_bytes()
    with urllib.request.urlopen(src, timeout=10) as resp:
        return resp.read()


def _to_jpeg(raw: bytes) -> bytes:
    from PIL import Image

    with Image.open(io.BytesIO(raw)) as img:
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[3])
            rgb = bg
        else:
            rgb = img.convert("RGB")
        out = io.BytesIO()
        rgb.save(out, format="JPEG", quality=90)
        return out.getvalue()


@router.get("/image")
def catalog_image(src: str = Query(..., max_length=2048)) -> Response:
    """Convert WebP product images to JPEG on the fly for Meta Commerce / WhatsApp compatibility."""
    try:
        raw = _load_image_bytes(src)
        jpeg = _to_jpeg(raw)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"Image conversion failed: {exc}") from exc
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
    return {"queued": runtime.requester().everything()}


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
