"""Plugin configuration read from the store ``extra_settings`` (SRP: parsing only, no I/O)."""

from dataclasses import dataclass
import json
from typing import Any, Mapping, Tuple

from app.core.security import decrypt_field

CATALOG_ID_KEY = "meta_catalog_catalog_id"
ACCESS_TOKEN_KEY = "meta_catalog_access_token"  # "access_token" in the key: stored encrypted and masked by the core
GRAPH_VERSION_KEY = "meta_catalog_graph_version"
API_SYNC_KEY = "meta_catalog_api_sync"
COLLECTION_CATEGORY_IDS_KEY = "meta_catalog_collection_category_ids"

DEFAULT_GRAPH_VERSION = "v24.0"


def _clean_version(value: Any) -> str:
    text = str(value or "").strip()
    if len(text) > 1 and text[0] == "v" and text[1:].replace(".", "", 1).isdigit():
        return text
    return DEFAULT_GRAPH_VERSION


def _as_bool(value: Any, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def clean_catalog_id(value: Any) -> str:
    text = str(value or "").strip()
    return text if text.isdigit() and 5 <= len(text) <= 25 else ""


def _clean_int_tuple(value: Any) -> Tuple[int, ...]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return ()
    if not isinstance(value, (list, tuple)):
        return ()
    result = []
    for item in value:
        try:
            cid = int(item)
        except (TypeError, ValueError):
            continue
        if cid > 0 and cid not in result:
            result.append(cid)
    return tuple(result)


@dataclass(frozen=True)
class MetaCatalogConfig:
    catalog_id: str = ""
    access_token: str = ""
    graph_version: str = DEFAULT_GRAPH_VERSION
    api_sync: bool = True
    collection_category_ids: Tuple[int, ...] = ()

    @property
    def api_ready(self) -> bool:
        """Push changes through the Catalog Batch API (otherwise Meta reads the scheduled feed)."""
        return bool(self.catalog_id and self.access_token and self.api_sync)

    @classmethod
    def from_settings(cls, extra: Mapping[str, Any]) -> "MetaCatalogConfig":
        extra = extra or {}
        return cls(
            catalog_id=clean_catalog_id(extra.get(CATALOG_ID_KEY)),
            access_token=(decrypt_field(extra.get(ACCESS_TOKEN_KEY) or "") or "").strip(),
            graph_version=_clean_version(extra.get(GRAPH_VERSION_KEY)),
            api_sync=_as_bool(extra.get(API_SYNC_KEY), default=True),
            collection_category_ids=_clean_int_tuple(extra.get(COLLECTION_CATEGORY_IDS_KEY)),
        )
