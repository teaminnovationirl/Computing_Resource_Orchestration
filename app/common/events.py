"""The live-update hub interface (message 12). The hub is app/e4_monitoring/hub.py (slice E4-4, D-237): it routes
job_state, sitting, capacity, admission, alert, evaluation and monitor events to the topics of PRODUCT_SPEC section 15 and sends
each page only its type's allow-listed fields (section 19); an event of another type is dropped and logged. Each
engine builds its own events (D-54); every value must be JSON."""
from __future__ import annotations

from typing import Any, Protocol


class Hub(Protocol):
    def publish(self, event: dict[str, Any]) -> None:
        """Push one event to the pages; only outside a transaction (invariant 3)."""
        ...
