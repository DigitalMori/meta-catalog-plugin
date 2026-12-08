"""Catalog Batch API client: POST /{catalog_id}/items_batch and GET /{catalog_id}/check_batch_request_status."""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol

import httpx

from app.plugins.meta_catalog.config import MetaCatalogConfig

GRAPH_BASE_URL = "https://graph.facebook.com"
TIMEOUT_SECONDS = 30.0
MAX_REQUESTS_PER_CALL = 1000  # Meta accepts up to 5000; smaller calls fail (and retry) less at once
_TRANSIENT_GRAPH_CODES = {1, 2, 4, 17, 32, 341, 613}


class CatalogApiError(Exception):
    def __init__(self, message: str, retryable: bool):
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class BatchStatus:
    status: str  # in_progress, finished, error
    errors_count: int = 0
    errors: List[Dict[str, Any]] = field(default_factory=list)  # [{"id": retailer_id, "message": ...}]


class ICatalogClient(Protocol):
    def items_batch(self, requests: List[Dict[str, Any]]) -> List[str]: ...

    def batch_status(self, handle: str) -> BatchStatus: ...

    def product_sets(self) -> List[Dict[str, str]]: ...

    def create_product_set(self, name: str, filter_rule: Dict[str, Any]) -> None: ...

    def delete_product_set(self, set_id: str) -> None: ...


class CatalogBatchClient:
    def __init__(self, config: MetaCatalogConfig, http: Optional[httpx.Client] = None):
        self._config = config
        self._http = http or httpx.Client(timeout=TIMEOUT_SECONDS)

    def _url(self, edge: str) -> str:
        return f"{GRAPH_BASE_URL}/{self._config.graph_version}/{self._config.catalog_id}/{edge}"

    def _call(self, method: str, edge: str, **kwargs: Any) -> Dict[str, Any]:
        if not self._config.api_ready:
            raise CatalogApiError("Catalog API not configured", retryable=False)
        params = {"access_token": self._config.access_token, **kwargs.pop("params", {})}
        try:
            response = self._http.request(method, self._url(edge), params=params, **kwargs)
        except httpx.HTTPError as exc:
            raise CatalogApiError(f"Catalog API unreachable: {exc.__class__.__name__}", retryable=True) from exc
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        if response.status_code >= 400 or (isinstance(payload, dict) and "error" in payload):
            error = payload.get("error", {}) if isinstance(payload, dict) else {}
            code = error.get("code") if isinstance(error, dict) else None
            message = str(error.get("message") or "")[:200] if isinstance(error, dict) else ""
            retryable = response.status_code >= 500 or response.status_code == 429 or code in _TRANSIENT_GRAPH_CODES
            raise CatalogApiError(f"HTTP {response.status_code}, code {code}: {message}", retryable=retryable)
        return payload if isinstance(payload, dict) else {}

    def items_batch(self, requests: List[Dict[str, Any]]) -> List[str]:
        """Send up to MAX_REQUESTS_PER_CALL item requests; returns the handles to check later."""
        body = {"item_type": "PRODUCT_ITEM", "allow_upsert": True, "requests": requests}
        return [str(h) for h in self._call("POST", "items_batch", json=body).get("handles") or []]

    def batch_status(self, handle: str) -> BatchStatus:
        data = self._call("GET", "check_batch_request_status", params={"handle": handle}).get("data") or [{}]
        entry = data[0] if isinstance(data, list) and data else {}
        errors = [
            {"id": str(e.get("id") or ""), "message": str(e.get("message") or "")[:300]}
            for e in (entry.get("errors") or []) if isinstance(e, dict)
        ]
        return BatchStatus(
            status=str(entry.get("status") or "in_progress"),
            errors_count=int(entry.get("errors_total_count") or len(errors)),
            errors=errors,
        )

    def product_sets(self) -> List[Dict[str, str]]:
        """Return existing ``[{id, name}]`` Product Sets in the Meta catalog."""
        data = self._call("GET", "product_sets", params={"fields": "id,name", "limit": 200}).get("data") or []
        return [
            {"id": str(entry["id"]), "name": str(entry.get("name") or "").strip()}
            for entry in data if isinstance(entry, dict) and entry.get("id") and entry.get("name")
        ]

    def create_product_set(self, name: str, filter_rule: Dict[str, Any]) -> None:
        """Create a dynamic Product Set (WhatsApp Collection) filtered by ``filter_rule``."""
        import json
        self._call("POST", "product_sets", json={"name": name, "filter": json.dumps(filter_rule)})

    def delete_product_set(self, set_id: str) -> None:
        """Delete a Product Set by its Meta ID (endpoint is ``/{version}/{set_id}``, not under ``/{catalog_id}``)."""
        url = f"{GRAPH_BASE_URL}/{self._config.graph_version}/{set_id}"
        headers = {"Authorization": f"Bearer {self._config.access_token}"}
        try:
            response = self._http.request("DELETE", url, headers=headers)
        except httpx.HTTPError as exc:
            raise CatalogApiError(f"Catalog API unreachable: {exc.__class__.__name__}", retryable=True) from exc
        if response.status_code >= 400:
            raise CatalogApiError(
                f"HTTP {response.status_code} deleting product set {set_id}: {response.text[:200]}",
                retryable=response.status_code >= 500,
            )
