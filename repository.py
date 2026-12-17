"""Persistence of the sync queue, the synced items, the batches and the plugin state (caller commits)."""

from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.utils import utc_now
from app.plugins.meta_catalog.models import (
    MetaCatalogBatchORM,
    MetaCatalogItemORM,
    MetaCatalogQueueORM,
    MetaCatalogStateORM,
)

PENDING, SENDING = "pending", "sending"
CLAIM_LEASE = timedelta(minutes=10)
MAX_STORED_ERRORS = 50


class SyncQueueRepository:
    def __init__(self, session: Session):
        self._session = session

    def request(self, product_ids: Iterable[int], now: Optional[datetime] = None) -> int:
        """Queue products for sync (coalesced: an already queued product is just made due again)."""
        when = now or utc_now()
        added = 0
        for product_id in dict.fromkeys(int(p) for p in product_ids if p):
            row = self._session.query(MetaCatalogQueueORM).filter_by(product_id=product_id).first()
            if row is not None:
                if row.status == PENDING:
                    row.next_attempt_at, row.attempts, row.last_error = when, 0, None
                continue
            try:
                with self._session.begin_nested():
                    self._session.add(MetaCatalogQueueORM(product_id=product_id, next_attempt_at=when, requested_at=when))
                added += 1
            except IntegrityError:
                continue  # queued concurrently
        return added

    def claim_due(self, now: datetime, limit: int) -> List[MetaCatalogQueueORM]:
        candidates = (
            self._session.query(MetaCatalogQueueORM.id)
            .filter(MetaCatalogQueueORM.status.in_((PENDING, SENDING)), MetaCatalogQueueORM.next_attempt_at <= now)
            .order_by(MetaCatalogQueueORM.next_attempt_at, MetaCatalogQueueORM.id)
            .limit(limit)
            .all()
        )
        claimed: List[MetaCatalogQueueORM] = []
        for (pk,) in candidates:
            taken = (
                self._session.query(MetaCatalogQueueORM)
                .filter(MetaCatalogQueueORM.id == pk, MetaCatalogQueueORM.status.in_((PENDING, SENDING)),
                        MetaCatalogQueueORM.next_attempt_at <= now)
                .update({"status": SENDING, "next_attempt_at": now + CLAIM_LEASE}, synchronize_session=False)
            )
            if taken:
                claimed.append(self._session.get(MetaCatalogQueueORM, pk, populate_existing=True))
        return claimed

    def done(self, rows: Iterable[MetaCatalogQueueORM]) -> None:
        for row in rows:
            self._session.delete(row)

    def retry_later(self, rows: Iterable[MetaCatalogQueueORM], error: str, next_attempt_at: datetime) -> None:
        for row in rows:
            row.status, row.next_attempt_at, row.last_error = PENDING, next_attempt_at, error[:500]
            row.attempts = (row.attempts or 0) + 1

    def pending_count(self) -> int:
        return self._session.query(func.count(MetaCatalogQueueORM.id)).scalar() or 0

    def failing(self, limit: int = 20) -> List[MetaCatalogQueueORM]:
        return (self._session.query(MetaCatalogQueueORM).filter(MetaCatalogQueueORM.last_error.isnot(None))
                .order_by(MetaCatalogQueueORM.id).limit(limit).all())


class CatalogItemRepository:
    def __init__(self, session: Session):
        self._session = session

    def hashes_for(self, product_id: int) -> Dict[str, str]:
        rows = self._session.query(MetaCatalogItemORM).filter_by(product_id=product_id).all()
        return {row.retailer_id: row.content_hash for row in rows}

    def save(self, retailer_id: str, product_id: int, digest: str, now: datetime) -> None:
        row = self._session.query(MetaCatalogItemORM).filter_by(retailer_id=retailer_id).first()
        if row is None:
            row = MetaCatalogItemORM(retailer_id=retailer_id, product_id=product_id)
            self._session.add(row)
        row.product_id, row.content_hash, row.synced_at, row.last_error = product_id, digest, now, None

    def remove(self, retailer_id: str) -> None:
        self._session.query(MetaCatalogItemORM).filter_by(retailer_id=retailer_id).delete(synchronize_session=False)

    def record_error(self, retailer_id: str, message: str) -> None:
        row = self._session.query(MetaCatalogItemORM).filter_by(retailer_id=retailer_id).first()
        if row is not None:
            row.last_error = message[:500]
            row.content_hash = ""  # resend on the next sync of this product

    def invalidate_hashes(self) -> None:
        """Forget what was sent, so the next sync resends every item (Meta then refetches its images)."""
        self._session.query(MetaCatalogItemORM).update({MetaCatalogItemORM.content_hash: ""}, synchronize_session=False)

    def product_ids(self) -> List[int]:
        return [pid for (pid,) in self._session.query(MetaCatalogItemORM.product_id).distinct().all()]

    def count(self) -> int:
        return self._session.query(func.count(MetaCatalogItemORM.id)).scalar() or 0

    def with_errors(self, limit: int = 50) -> List[MetaCatalogItemORM]:
        return (self._session.query(MetaCatalogItemORM).filter(MetaCatalogItemORM.last_error.isnot(None))
                .order_by(MetaCatalogItemORM.retailer_id).limit(limit).all())


class BatchRepository:
    def __init__(self, session: Session):
        self._session = session

    def record(self, handles: Iterable[str], requests: int, now: datetime) -> None:
        for handle in handles:
            self._session.add(MetaCatalogBatchORM(handle=str(handle)[:255], requests=requests, created_at=now))

    def in_progress(self, limit: int = 10) -> List[MetaCatalogBatchORM]:
        return (self._session.query(MetaCatalogBatchORM).filter_by(status="in_progress")
                .order_by(MetaCatalogBatchORM.id).limit(limit).all())

    def finish(self, batch: MetaCatalogBatchORM, status: str, errors: List[Dict[str, Any]], errors_count: int, now: datetime) -> None:
        batch.status, batch.errors_count, batch.checked_at = status, errors_count, now
        batch.errors = errors[:MAX_STORED_ERRORS]

    def touch(self, batch: MetaCatalogBatchORM, now: datetime) -> None:
        batch.checked_at = now

    def recent(self, limit: int = 20) -> List[MetaCatalogBatchORM]:
        return self._session.query(MetaCatalogBatchORM).order_by(MetaCatalogBatchORM.id.desc()).limit(limit).all()


class StateRepository:
    def __init__(self, session: Session):
        self._session = session

    def get(self, key: str) -> Optional[str]:
        row = self._session.get(MetaCatalogStateORM, key)
        return row.value if row else None

    def set(self, key: str, value: str) -> None:
        row = self._session.get(MetaCatalogStateORM, key)
        if row is None:
            self._session.add(MetaCatalogStateORM(key=key, value=value))
        else:
            row.value = value
