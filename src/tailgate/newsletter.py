"""Newsletter opt-in integration (Listmonk).

Best-effort subscribe: a failure never blocks order creation. The deploying
application supplies the Listmonk API URL/token/list via config; the HTTP
client is injectable for tests.
"""

from __future__ import annotations

import httpx2

from .config import NewsletterConfig


class NewsletterClient:
    def __init__(
        self,
        config: NewsletterConfig,
        client: httpx2.AsyncClient | None = None,
    ) -> None:
        self.config = config
        self._client = client

    def _client_or_default(self) -> httpx2.AsyncClient:
        if self._client is None:
            self._client = httpx2.AsyncClient(
                base_url=self.config.api_url or "",
                headers={"Authorization": f"Bearer {self.config.api_token or ''}"},
            )
        return self._client

    async def subscribe(self, email: str, name: str) -> bool:
        """Add a subscriber with *pending* status (double opt-in handles consent)."""
        if not self.config.enabled or not self.config.api_url or not self.config.list_id:
            return False
        body = {
            "email": email,
            "name": name,
            "status": "pending",
            "lists": [self.config.list_id],
        }
        try:
            response = await self._client_or_default().post("/api/subscribers", json=body)
        except Exception:
            return False  # best-effort: an outage must not break checkout
        return response.status_code in (200, 201)
