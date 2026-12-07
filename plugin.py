from typing import Any, Dict, List, Optional

from fastapi import APIRouter
from sqlalchemy.orm import Session

from app.core.i18n import N_
from app.core.plugins import BasePlugin
from app.plugins.meta_catalog import runtime
from app.plugins.meta_catalog.config import (
    ACCESS_TOKEN_KEY,
    API_SYNC_KEY,
    CATALOG_ID_KEY,
    DEFAULT_GRAPH_VERSION,
    GRAPH_VERSION_KEY,
)
from app.plugins.meta_catalog.models import (
    MetaCatalogBatchORM,
    MetaCatalogItemORM,
    MetaCatalogQueueORM,
    MetaCatalogStateORM,
)
from app.plugins.meta_catalog.router import MANAGE_PERMISSION
from app.plugins.meta_catalog.router import router as meta_catalog_router

ADMIN_TEMPLATE = "meta_catalog/templates/admin.jinja2"


class MetaCatalogPlugin(BasePlugin):
    """Facebook & Instagram Shop / Advantage+ catalog: products pushed with the Catalog Batch API, or a feed."""

    id = "meta_catalog"
    name = "Meta Catalog"
    version = "1.0.10"
    description = "Keeps your Facebook and Instagram product catalog in sync: prices, stock and images."
    author = "ZenShop Team"

    def __init__(self) -> None:
        runtime.subscribe()
        runtime.start_if_configured()

    def on_enable(self, session: Session) -> None:
        runtime.start_if_configured()

    def on_uninstall(self, session: Session) -> None:
        runtime.unsubscribe()

    def on_settings_update(self, settings_data: Dict[str, Any], session: Session) -> None:
        runtime.start_if_configured()  # e.g. the catalog was just connected

    # ---- product events (dispatched by the core to enabled plugins) ----
    def on_product_create(self, product: Any, session: Session) -> None:
        runtime.requester().products([product.id])

    def on_product_update(self, product: Any, session: Session) -> None:
        runtime.requester().products([product.id])

    def on_product_delete(self, product_id: int, session: Session) -> None:
        runtime.requester().products([product_id])

    # ---- capabilities ----
    def get_permissions(self) -> List[Dict[str, str]]:
        return [{"code": MANAGE_PERMISSION, "description": N_("Monitor and resync the Meta product catalog")}]

    def get_models(self) -> List[Any]:
        return [MetaCatalogQueueORM, MetaCatalogItemORM, MetaCatalogBatchORM, MetaCatalogStateORM]

    def get_api_router(self) -> Optional[APIRouter]:
        return meta_catalog_router

    def get_navigation_items(self) -> List[Dict[str, Any]]:
        return [{
            "url": "/backoffice/plugins/meta_catalog/catalog",
            "title": N_("Meta catalog"),
            "icon": "ti ti-building-store",
            "active_view": "meta_catalog",
            "permission": MANAGE_PERMISSION,
        }]

    def get_backoffice_pages(self) -> List[Dict[str, Any]]:
        return [{"slug": "catalog", "template": ADMIN_TEMPLATE, "permission": MANAGE_PERMISSION, "active_view": "meta_catalog"}]

    def get_extra_settings_schema(self) -> List[Dict[str, Any]]:
        return [
            {
                "key": CATALOG_ID_KEY,
                "label": N_("Meta catalog ID"),
                "type": "text",
                "default": "",
                "description": N_("ID of the catalog in Commerce Manager (Catalog > Settings)."),
            },
            {
                "key": ACCESS_TOKEN_KEY,
                "label": N_("Catalog access token"),
                "type": "text",
                "default": "",
                "description": N_("System user token with the catalog_management permission, from Business Settings. Stored encrypted."),
            },
            {
                "key": API_SYNC_KEY,
                "label": N_("Sync through the API"),
                "type": "boolean",
                "default": True,
                "description": N_("Send changes to Meta as they happen. Turn it off to use only the scheduled feed shown on the Meta catalog page."),
            },
            {
                "key": GRAPH_VERSION_KEY,
                "label": N_("Graph API version"),
                "type": "text",
                "default": DEFAULT_GRAPH_VERSION,
                "description": N_("Graph API version used for the catalog, e.g. v24.0."),
            },
        ]
