"""HTTP adapter of the Meta Catalog plugin, mounted under /api/v1/plugins/meta_catalog."""

from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.core.permissions import require_permission
from app.db.session import get_db
from app.repositories.settings import SettingsRepository
from app.plugins.meta_catalog import runtime
from app.plugins.meta_catalog.config import MetaCatalogConfig
from app.plugins.meta_catalog.core_adapter import feed_key, feed_key_matches, public_base_url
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
    }


@router.post("/admin/sync-all", dependencies=[Depends(require_permission(MANAGE_PERMISSION))])
def admin_sync_all(config: MetaCatalogConfig = Depends(get_catalog_config)) -> Dict[str, int]:
    if not config.api_ready:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Set the catalog ID and the access token first.")
    return {"queued": runtime.requester().everything()}


@router.post("/admin/run", dependencies=[Depends(require_permission(MANAGE_PERMISSION))])
def admin_run() -> Dict[str, Any]:
    """One synchronous sync pass, to see the outcome right away."""
    stats = runtime.synchronizer().run()
    if stats is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Set the catalog ID and the access token first.")
    return {"products": stats.products, "upserts": stats.upserts, "deletes": stats.deletes, "failed": stats.failed, "error": stats.error}
