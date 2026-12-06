"""The only module of the plugin that touches ZenShop internals (unit of work, settings, products, orders)."""

import hmac
from typing import Any, List, Optional

from app.core.collaborators import get_plugin_manager, order_details_for
from app.core.config import settings
from app.core.exceptions import EntityNotFoundError
from app.core.security import derive_cryptographic_key
from app.core.uow import SqlAlchemyUnitOfWork
from app.db.models import CategoryORM, ProductORM
from app.plugins.meta_catalog.config import MetaCatalogConfig
from app.plugins.meta_catalog.item_builder import CatalogContext

PLUGIN_ID = "meta_catalog"


def public_base_url() -> str:
    return str(settings.PUBLIC_BASE_URL).rstrip("/")


def feed_key() -> str:
    """Secret part of the feed URL, derived from the application secret (stable, nothing to store)."""
    return derive_cryptographic_key("meta-catalog-feed", length=16).hex()


def feed_key_matches(candidate: Optional[str]) -> bool:
    return bool(candidate) and hmac.compare_digest(str(candidate), feed_key())


class CoreCatalogGateway:
    """Implements ``ICatalogGateway`` on the core unit of work."""

    def unit_of_work(self) -> SqlAlchemyUnitOfWork:
        return SqlAlchemyUnitOfWork()

    def enabled(self, uow: Any) -> bool:
        return get_plugin_manager().is_enabled(PLUGIN_ID, session=uow.session)

    def _store(self, uow: Any) -> Any:
        return uow.settings.get_settings(1)

    def config(self, uow: Any) -> MetaCatalogConfig:
        return MetaCatalogConfig.from_settings(getattr(self._store(uow), "extra_settings", None) or {})

    def context(self, uow: Any) -> CatalogContext:
        store = self._store(uow)
        return CatalogContext(
            base_url=public_base_url(),
            currency=str(getattr(store, "currency", None) or "EUR"),
            store_name=str(getattr(store, "store_name", None) or ""),
        )

    def product(self, uow: Any, product_id: int) -> Optional[Any]:
        return uow.products.get_with_relations(product_id)

    def all_product_ids(self, uow: Any) -> List[int]:
        return [pid for (pid,) in uow.session.query(ProductORM.id).order_by(ProductORM.id).all()]

    def category_names(self, uow: Any) -> List[str]:
        rows = uow.session.query(CategoryORM.name).order_by(CategoryORM.name).all()
        return [str(name).strip() for (name,) in rows if name and str(name).strip()]

    def order_product_ids(self, uow: Any, order_id: int) -> List[int]:
        try:
            order = order_details_for(uow)(order_id)
        except EntityNotFoundError:
            return []
        return [item.product_id for item in (order.items or []) if item.product_id]
