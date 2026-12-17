"""Catalog synchronisation (application services, ports injected).

- ``SyncRequester`` queues products touched by product edits and by orders (stock changes).
- ``CatalogSynchronizer`` sends only what changed (create/update by hash, delete for items that are
  gone), follows Meta's asynchronous batch results, and once a day re-queues the whole catalog.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, ContextManager, Dict, Iterable, List, Optional, Protocol

from app.core.utils import utc_now
from app.plugins.meta_catalog.catalog_client import MAX_REQUESTS_PER_CALL, CatalogApiError, ICatalogClient
from app.plugins.meta_catalog.config import MetaCatalogConfig
from app.plugins.meta_catalog.core_adapter import collection_specs
from app.plugins.meta_catalog.item_builder import CatalogContext, build_items, content_hash
from app.plugins.meta_catalog.repository import (
    BatchRepository,
    CatalogItemRepository,
    StateRepository,
    SyncQueueRepository,
)

logger = logging.getLogger(__name__)

FULL_SYNC_KEY = "last_full_sync"
FULL_SYNC_EVERY = timedelta(hours=24)
MAX_DELAY = timedelta(hours=6)


def retry_delay(attempts: int) -> timedelta:
    return min(timedelta(minutes=1) * (2 ** max(attempts - 1, 0)), MAX_DELAY)


class ICatalogGateway(Protocol):
    def unit_of_work(self) -> ContextManager[Any]: ...

    def enabled(self, uow: Any) -> bool: ...

    def config(self, uow: Any) -> MetaCatalogConfig: ...

    def context(self, uow: Any) -> CatalogContext: ...

    def product(self, uow: Any, product_id: int) -> Optional[Any]: ...

    def all_product_ids(self, uow: Any) -> List[int]: ...

    def order_product_ids(self, uow: Any, order_id: int) -> List[int]: ...


@dataclass
class SyncStats:
    products: int = 0
    upserts: int = 0
    deletes: int = 0
    failed: bool = False
    error: str = ""


class SyncRequester:
    """Entry point of the triggers: product events, order events and the backoffice buttons."""

    def __init__(self, gateway: ICatalogGateway, on_requested: Callable[[], None]):
        self._gateway = gateway
        self._on_requested = on_requested

    def _queue(self, uow: Any, product_ids: Iterable[int]) -> bool:
        if not self._gateway.enabled(uow) or not self._gateway.config(uow).api_ready:
            return False
        SyncQueueRepository(uow.session).request(product_ids)
        uow.commit()
        return True

    def products(self, product_ids: Iterable[int]) -> None:
        ids = [int(p) for p in product_ids if p]
        if not ids:
            return
        with self._gateway.unit_of_work() as uow:
            queued = self._queue(uow, ids)
        if queued:
            self._on_requested()

    def order(self, order_id: int, **_: Any) -> None:
        """An order changes stock (placed, cancelled, refunded...): resync its products."""
        with self._gateway.unit_of_work() as uow:
            queued = self._queue(uow, self._gateway.order_product_ids(uow, order_id))
        if queued:
            self._on_requested()

    def everything(self, force: bool = False) -> int:
        """Queue every product; ``force`` also resends items whose content did not change."""
        with self._gateway.unit_of_work() as uow:
            items = CatalogItemRepository(uow.session)
            ids = set(self._gateway.all_product_ids(uow)) | set(items.product_ids())
            if force and self._gateway.enabled(uow) and self._gateway.config(uow).api_ready:
                items.invalidate_hashes()
            queued = self._queue(uow, sorted(ids))
        if queued:
            self._on_requested()
        return len(ids) if queued else 0


class CatalogSynchronizer:
    def __init__(
        self,
        gateway: ICatalogGateway,
        client_factory: Callable[[MetaCatalogConfig], ICatalogClient],
        clock: Callable[[], datetime] = utc_now,
    ):
        self._gateway = gateway
        self._client_factory = client_factory
        self._clock = clock

    def run(self, limit: int = 50) -> Optional[SyncStats]:
        """One pass: daily reconciliation if due, sync of due products, then batch results."""
        with self._gateway.unit_of_work() as uow:
            if not self._gateway.enabled(uow):
                return None
            config = self._gateway.config(uow)
            if not config.api_ready:
                return None
            client = self._client_factory(config)
            self._schedule_full_sync(uow, client, config)
            stats = self._sync_due(uow, client, self._gateway.context(uow), limit)
            self._check_batches(uow, client)
            return stats

    def sync_collections(self) -> Dict[str, Any]:
        """Create missing and delete unselected Meta Product Sets; returns ``{created, deleted, errors}``."""
        with self._gateway.unit_of_work() as uow:
            if not self._gateway.enabled(uow):
                return {"created": 0, "deleted": 0, "errors": []}
            config = self._gateway.config(uow)
            if not config.api_ready:
                return {"created": 0, "deleted": 0, "errors": []}
            return self._sync_collections(uow, self._client_factory(config), config)

    def _sync_collections(self, uow: Any, client: ICatalogClient, config: MetaCatalogConfig) -> Dict[str, Any]:
        """Sync Meta Product Sets with the selected store categories (creates missing, deletes unselected)."""
        categories_fn = getattr(self._gateway, "categories", None)
        if not callable(categories_fn):
            return {"created": 0, "deleted": 0, "errors": []}
        created, deleted, errors = 0, 0, []
        try:
            all_cats = categories_fn(uow)
            specs = collection_specs(all_cats, config.collection_category_ids)
            existing_all: Dict[str, List[str]] = {}
            for ps in client.product_sets():
                existing_all.setdefault(ps["name"].lower(), []).append(ps["id"])
        except Exception as exc:
            logger.warning("Meta catalog collection sync skipped: %s", exc)
            return {"created": 0, "deleted": 0, "errors": [str(exc)]}

        desired_names = {spec["name"].lower() for spec in specs}
        managed_names = {
            name.lower()
            for c in all_cats
            for name in (c["name"], c["path"].replace(" > ", " - "))
            if name
        }
        for name_lower, set_ids in list(existing_all.items()):
            to_delete = (
                set_ids if (name_lower in managed_names and name_lower not in desired_names)
                else set_ids[1:] if (name_lower in desired_names and len(set_ids) > 1)
                else []
            )
            for set_id in to_delete:
                try:
                    client.delete_product_set(set_id)
                    deleted += 1
                except Exception as exc:
                    logger.warning("Meta catalog collection delete %r failed: %s", name_lower, exc)
                    errors.append(f"delete {name_lower}: {exc}")
            if name_lower in managed_names and name_lower not in desired_names:
                existing_all.pop(name_lower, None)

        for spec in specs:
            if spec["name"].lower() in existing_all:
                continue
            try:
                client.create_product_set(spec["name"], {"product_type": {"is_any": spec["paths"]}})
                existing_all[spec["name"].lower()] = [""]
                created += 1
            except Exception as exc:
                logger.warning("Meta catalog collection %r failed: %s", spec["name"], exc)
                errors.append(f"create {spec['name']}: {exc}")
        return {"created": created, "deleted": deleted, "errors": errors}

    # ---- daily reconciliation (catches stock changes that emit no event, e.g. goods received) ----
    def _schedule_full_sync(self, uow: Any, client: ICatalogClient, config: MetaCatalogConfig) -> None:
        state = StateRepository(uow.session)
        now = self._clock()
        last = state.get(FULL_SYNC_KEY)
        try:
            due = last is None or now - datetime.fromisoformat(last) >= FULL_SYNC_EVERY
        except ValueError:
            due = True
        if due:
            ids = set(self._gateway.all_product_ids(uow)) | set(CatalogItemRepository(uow.session).product_ids())
            SyncQueueRepository(uow.session).request(ids, now=now)
            self._sync_collections(uow, client, config)
            state.set(FULL_SYNC_KEY, now.isoformat())
            uow.commit()

    # ---- products ----
    def _sync_due(self, uow: Any, client: ICatalogClient, ctx: CatalogContext, limit: int) -> SyncStats:
        queue, items = SyncQueueRepository(uow.session), CatalogItemRepository(uow.session)
        now = self._clock()
        claimed = queue.claim_due(now, limit)
        uow.commit()
        stats = SyncStats(products=len(claimed))
        if not claimed:
            return stats

        requests: List[Dict[str, Any]] = []
        upserts: List[tuple] = []
        deletes: List[str] = []
        for row in claimed:
            wanted = build_items(self._gateway.product(uow, row.product_id), ctx)
            stored = items.hashes_for(row.product_id)
            for retailer_id, item in wanted.items():
                digest = content_hash(item)
                if stored.get(retailer_id) != digest:
                    requests.append({"method": "UPDATE", "data": item})
                    upserts.append((retailer_id, row.product_id, digest))
            for retailer_id in stored.keys() - wanted.keys():
                requests.append({"method": "DELETE", "data": {"id": retailer_id}})
                deletes.append(retailer_id)

        handles: List[str] = []
        try:
            for start in range(0, len(requests), MAX_REQUESTS_PER_CALL):
                handles.extend(client.items_batch(requests[start:start + MAX_REQUESTS_PER_CALL]))
        except CatalogApiError as exc:
            # Items are upserts and deletes by id: resending the whole pass later is safe.
            logger.warning("Meta catalog sync failed (%s): %s", "will retry" if exc.retryable else "not retryable", exc)
            attempts = max((row.attempts or 0) for row in claimed) + 1
            delay = retry_delay(attempts) if exc.retryable else MAX_DELAY
            queue.retry_later(claimed, str(exc), now + delay)
            uow.commit()
            stats.failed, stats.error = True, str(exc)
            return stats

        for retailer_id, product_id, digest in upserts:
            items.save(retailer_id, product_id, digest, now)
        for retailer_id in deletes:
            items.remove(retailer_id)
        if requests:
            BatchRepository(uow.session).record(handles, len(requests), now)
        queue.done(claimed)
        uow.commit()
        stats.upserts, stats.deletes = len(upserts), len(deletes)
        return stats

    # ---- Meta's asynchronous results ----
    def _check_batches(self, uow: Any, client: ICatalogClient) -> None:
        batches, items = BatchRepository(uow.session), CatalogItemRepository(uow.session)
        now = self._clock()
        for batch in batches.in_progress():
            try:
                result = client.batch_status(batch.handle)
            except CatalogApiError as exc:
                logger.info("Meta catalog batch %s not checked yet: %s", batch.handle, exc)
                batches.touch(batch, now)
                continue
            if result.status == "in_progress":
                batches.touch(batch, now)
                continue
            for error in result.errors:
                if error.get("id"):
                    items.record_error(error["id"], error.get("message") or "rejected by Meta")
            batches.finish(batch, result.status, result.errors, result.errors_count, now)
        uow.commit()
