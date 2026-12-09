"""Safe download and JPEG conversion of a product image (SRP: no HTTP routing, no ZenShop internals).

The converter endpoint only serves URLs this plugin signed, and this module still refuses what must never be
fetched on behalf of a URL: non-public hosts (internal network, cloud metadata), redirects, oversized bodies and
decompression bombs.
"""

import io
import ipaddress
import socket
from typing import Callable, Iterable, Optional
from urllib.parse import urlsplit

import httpx

from app.core.security import is_ip_private_or_reserved, is_private_hostname

MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
FETCH_TIMEOUT_SECONDS = 10.0


class ImageRejected(Exception):
    """The image cannot be served (the message is for logs, never for the client)."""


def _resolve(host: str) -> Iterable[str]:
    return {item[4][0] for item in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)}


def assert_public_http_url(url: str, resolver: Callable[[str], Iterable[str]] = _resolve) -> None:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not host or parts.username or parts.password:
        raise ImageRejected("not an http(s) URL")
    if is_private_hostname(host):
        raise ImageRejected("private host")
    try:
        addresses = list(resolver(host))
    except OSError as exc:
        raise ImageRejected("unresolvable host") from exc
    if not addresses or any(is_ip_private_or_reserved(ipaddress.ip_address(a)) for a in addresses):
        raise ImageRejected("host resolves to a non-public address")


def fetch_remote_image(url: str, transport: Optional[httpx.BaseTransport] = None,
                       resolver: Callable[[str], Iterable[str]] = _resolve) -> bytes:
    """Body of ``url`` (public hosts only, no redirects, at most ``MAX_IMAGE_BYTES``)."""
    assert_public_http_url(url, resolver)
    try:
        with httpx.Client(timeout=FETCH_TIMEOUT_SECONDS, follow_redirects=False, transport=transport) as client:
            with client.stream("GET", url) as response:
                if response.status_code != 200:
                    raise ImageRejected(f"status {response.status_code}")
                body = bytearray()
                for chunk in response.iter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_IMAGE_BYTES:
                        raise ImageRejected("image too large")
    except httpx.HTTPError as exc:
        raise ImageRejected("download failed") from exc
    return bytes(body)


def to_jpeg(raw: bytes) -> bytes:
    from PIL import Image

    try:
        with Image.open(io.BytesIO(raw)) as img:
            if img.width * img.height > MAX_IMAGE_PIXELS:
                raise ImageRejected("image too large")
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                rgba = img.convert("RGBA")
                background = Image.new("RGB", rgba.size, (255, 255, 255))
                background.paste(rgba, mask=rgba.split()[3])
                rgb = background
            else:
                rgb = img.convert("RGB")
            out = io.BytesIO()
            rgb.save(out, format="JPEG", quality=90)
            return out.getvalue()
    except ImageRejected:
        raise
    except Exception as exc:
        raise ImageRejected("not a readable image") from exc
