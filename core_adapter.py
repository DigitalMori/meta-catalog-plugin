"""The only module of the plugin that touches ZenShop internals (unit of work, settings, products, orders)."""

import hashlib
import hmac
from typing import Any, Dict, Iterable, List, Optional

from app.core.collaborators import get_plugin_manager, order_details_for
from app.core.config import settings
from app.core.exceptions import EntityNotFoundError
from app.core.security import derive_cryptographic_key, safe_compare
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
    return safe_compare(candidate, feed_key())


def image_signature(src: str) -> str:
    """Signature of an image source URL: only URLs signed here are fetched by the image converter."""
    key = derive_cryptographic_key("meta-catalog-image", length=32)
    return hmac.new(key, src.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def image_signature_matches(src: str, candidate: Optional[str]) -> bool:
    return safe_compare(candidate, image_signature(src))


def category_tree(session: Any) -> List[Dict[str, Any]]:
    """Active categories ordered for tree rendering, with full ``Parent > Child`` path."""
    rows = (
        session.query(CategoryORM)
        .filter(CategoryORM.is_active.is_(True))
        .order_by(CategoryORM.position, CategoryORM.name)
        .all()
    )
    by_id = {c.id: c for c in rows}
    paths: Dict[int, str] = {}

    def _path(cid: int) -> str:
        if cid in paths:
            return paths[cid]
        parts: List[str] = []
        seen = set()
        cur = by_id.get(cid)
        while cur is not None and cur.id not in seen:
            seen.add(cur.id)
            parts.append(str(cur.name or "").strip())
            cur = by_id.get(cur.parent_id) if cur.parent_id else None
        paths[cid] = " > ".join(reversed(parts))
        return paths[cid]

    return [
        {"id": c.id, "name": str(c.name or "").strip(), "parent_id": c.parent_id, "path": _path(c.id)}
        for c in rows
    ]


def normalize_collection_ids(categories: List[Dict[str, Any]], selected_ids: Iterable[int]) -> List[int]:
    """Keep only valid category IDs whose ancestors are not also selected (prevents duplicate collections)."""
    by_id = {c["id"]: c for c in categories}
    selected = {int(cid) for cid in selected_ids if int(cid) in by_id}
    result: List[int] = []
    for c in categories:
        cid = c["id"]
        if cid not in selected:
            continue
        parent_id = c.get("parent_id")
        seen = {cid}
        has_selected_ancestor = False
        while parent_id and parent_id not in seen:
            seen.add(parent_id)
            if parent_id in selected:
                has_selected_ancestor = True
                break
            parent = by_id.get(parent_id)
            parent_id = parent.get("parent_id") if parent else None
        if not has_selected_ancestor:
            result.append(cid)
    return result


def collection_specs(categories: List[Dict[str, Any]], selected_ids: Iterable[int]) -> List[Dict[str, Any]]:
    """Return ``[{id, name, paths}]`` for each selected category (including all descendant ``product_type`` paths)."""
    children: Dict[Optional[int], List[int]] = {}
    by_id: Dict[int, Dict[str, Any]] = {}
    for c in categories:
        by_id[c["id"]] = c
        children.setdefault(c.get("parent_id"), []).append(c["id"])

    def _descendant_paths(root_id: int) -> List[str]:
        stack = [root_id]
        seen = set()
        out: List[str] = []
        while stack:
            cid = stack.pop(0)
            if cid in seen or cid not in by_id:
                continue
            seen.add(cid)
            out.append(by_id[cid]["path"])
            stack.extend(children.get(cid, []))
        return out

    specs: List[Dict[str, Any]] = []
    for cid in normalize_collection_ids(categories, selected_ids):
        cat = by_id[cid]
        specs.append({"id": cid, "name": cat["path"].replace(" > ", " - "), "paths": _descendant_paths(cid)})
    return specs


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
            image_signer=image_signature,
        )

    def product(self, uow: Any, product_id: int) -> Optional[Any]:
        return uow.products.get_with_relations(product_id)

    def all_product_ids(self, uow: Any) -> List[int]:
        return [pid for (pid,) in uow.session.query(ProductORM.id).order_by(ProductORM.id).all()]

    def categories(self, uow: Any) -> List[Dict[str, Any]]:
        return category_tree(uow.session)

    def category_names(self, uow: Any) -> List[str]:
        rows = uow.session.query(CategoryORM.name).order_by(CategoryORM.name).all()
        return [str(name).strip() for (name,) in rows if name and str(name).strip()]

    def order_product_ids(self, uow: Any, order_id: int) -> List[int]:
        try:
            order = order_details_for(uow)(order_id)
        except EntityNotFoundError:
            return []
        return [item.product_id for item in (order.items or []) if item.product_id]
