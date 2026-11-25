"""Background sync thread: woken on changes, and every few minutes for batch results and the daily resync."""

import logging
import threading
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

DEFAULT_INTERVAL_SECONDS = 600
BATCH_SIZE = 50


class BackgroundSync:
    def __init__(
        self,
        run: Callable[[int], Any],
        interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
        thread_factory: Callable[..., threading.Thread] = threading.Thread,
    ):
        self._run_pass = run
        self._interval = interval_seconds
        self._thread_factory = thread_factory
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None

    def kick(self) -> None:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = self._thread_factory(target=self._loop, name="meta-catalog-sync", daemon=True)
                self._thread.start()
        self._wake.set()

    def _loop(self) -> None:
        while True:
            self.run_once()
            self._wake.wait(timeout=self._interval)
            self._wake.clear()

    def run_once(self) -> None:
        try:
            while True:
                stats = self._run_pass(BATCH_SIZE)
                if not stats or stats.failed or stats.products < BATCH_SIZE:
                    return
        except Exception as exc:  # the thread must survive database or network errors
            logger.error("Meta catalog sync failed: %s", exc, exc_info=True)
