"""Composition root of the plugin: one requester, one synchronizer and one sync thread per process."""

from functools import lru_cache
from typing import Any, Optional

from app.core.collaborators import get_event_bus
from app.plugins.meta_catalog.catalog_client import CatalogBatchClient
from app.plugins.meta_catalog.core_adapter import CoreCatalogGateway
from app.plugins.meta_catalog.sync import CatalogSynchronizer, SyncRequester
from app.plugins.meta_catalog.worker import BackgroundSync

ORDER_EVENTS = ("order.created", "order.status_changed")


@lru_cache(maxsize=1)
def gateway() -> CoreCatalogGateway:
    return CoreCatalogGateway()


@lru_cache(maxsize=1)
def synchronizer() -> CatalogSynchronizer:
    return CatalogSynchronizer(gateway(), client_factory=CatalogBatchClient)


@lru_cache(maxsize=1)
def background() -> BackgroundSync:
    return BackgroundSync(run=lambda limit: synchronizer().run(limit))


def request_sync() -> None:
    """Ask the background thread to sync now."""
    background().kick()


@lru_cache(maxsize=1)
def requester() -> SyncRequester:
    return SyncRequester(gateway(), on_requested=lambda: request_sync())


def subscribe(bus: Optional[Any] = None) -> None:
    """Orders change stock: listen to them. Idempotent (the bus ignores duplicate handlers)."""
    target = bus or get_event_bus()
    for name in ORDER_EVENTS:
        target.subscribe(name, requester().order)


def unsubscribe(bus: Optional[Any] = None) -> None:
    target = bus or get_event_bus()
    for name in ORDER_EVENTS:
        target.unsubscribe(name, requester().order)


def start_if_configured() -> None:
    """At startup: resume pending work and the daily resync, only when the catalog is connected."""
    try:
        with gateway().unit_of_work() as uow:
            ready = gateway().enabled(uow) and gateway().config(uow).api_ready
    except Exception:
        return  # tables or settings not available yet (first start, migrations)
    if ready:
        request_sync()
