"""Plugin tables (created by the plugin synchronizer, never part of the core models)."""

from sqlalchemy import JSON, Column, DateTime, Integer, String

from app.core.utils import utc_now
from app.db.base import Base


class MetaCatalogQueueORM(Base):
    """Products waiting to be synced. One row per product: repeated edits coalesce."""

    __tablename__ = "meta_catalog_queue"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    product_id = Column(Integer, unique=True, nullable=False, index=True)  # no FK: deleted products must be removed too
    status = Column(String(20), nullable=False, default="pending", index=True)  # pending, sending
    attempts = Column(Integer, nullable=False, default=0)
    next_attempt_at = Column(DateTime, nullable=False, default=utc_now, index=True)
    last_error = Column(String(500), nullable=True)
    requested_at = Column(DateTime, nullable=False, default=utc_now)


class MetaCatalogItemORM(Base):
    """What the catalog holds for each item, as last sent (hash), so unchanged items are not resent."""

    __tablename__ = "meta_catalog_items"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    retailer_id = Column(String(100), unique=True, nullable=False, index=True)
    product_id = Column(Integer, nullable=False, index=True)
    content_hash = Column(String(64), nullable=False)
    synced_at = Column(DateTime, nullable=False, default=utc_now)
    last_error = Column(String(500), nullable=True)


class MetaCatalogBatchORM(Base):
    """A Catalog Batch API request: Meta processes it asynchronously and reports errors per item."""

    __tablename__ = "meta_catalog_batches"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    handle = Column(String(255), unique=True, nullable=False, index=True)
    status = Column(String(20), nullable=False, default="in_progress", index=True)  # in_progress, finished, error
    requests = Column(Integer, nullable=False, default=0)
    errors_count = Column(Integer, nullable=False, default=0)
    errors = Column(JSON, nullable=True)
    created_at = Column(DateTime, nullable=False, default=utc_now)
    checked_at = Column(DateTime, nullable=True)


class MetaCatalogStateORM(Base):
    """Small key/value state of the plugin (e.g. when the last full reconciliation ran)."""

    __tablename__ = "meta_catalog_state"

    key = Column(String(50), primary_key=True)
    value = Column(String(255), nullable=True)
