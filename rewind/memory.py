"""Document memory in Pinecone, reached through the Sprites connector gateway.

No auth header is sent: the gateway signs requests. The index URL comes from
REWIND_PINECONE_URL (it names your own connector, so it is never baked in here).
"""
import json
import os

import httpx

EXAMPLE_URL = "https://api.sprites.dev/v1/gateway/pinecone/<connector-id>/indexes/rewind-mem"
MISSING_URL = ("REWIND_PINECONE_URL is not set: set it to your Pinecone connector's index URL, "
               f"like {EXAMPLE_URL}")
NAMESPACE = "default"
UPSERT_PATH = "/records/namespaces/{ns}/upsert"
SEARCH_PATH = "/records/namespaces/{ns}/search"
DELETE_PATH = "/vectors/delete"
SEARCH_FIELDS = ["text", "path", "category", "title", "amount", "due_date"]


class MemoryNotConfigured(RuntimeError):
    pass


def base_url_from_env() -> str | None:
    """The index URL, or None if it is unset or still the README placeholder."""
    url = os.environ.get("REWIND_PINECONE_URL", "").strip()
    return url if url and "<" not in url else None


class Memory:
    def __init__(self, base_url: str | None, client: httpx.Client, namespace: str = NAMESPACE):
        self.namespace = namespace
        self.base_url = base_url.rstrip("/") if base_url else None
        self.client = client

    def _url(self, path: str) -> str:
        if not self.base_url:
            raise MemoryNotConfigured(MISSING_URL)
        return self.base_url + path

    def upsert(self, records: list[dict]) -> None:
        if not records:
            return
        # Pinecone metadata cannot be null, so drop None values.
        body = "\n".join(
            json.dumps({k: v for k, v in r.items() if v is not None}) for r in records
        ) + "\n"
        resp = self.client.post(
            self._url(UPSERT_PATH.format(ns=self.namespace)),
            content=body.encode(),
            headers={"Content-Type": "application/x-ndjson"},
        )
        resp.raise_for_status()

    def search(self, query: str, k: int = 5) -> list[dict]:
        resp = self.client.post(
            self._url(SEARCH_PATH.format(ns=self.namespace)),
            json={"query": {"inputs": {"text": query}, "top_k": k}, "fields": SEARCH_FIELDS},
        )
        resp.raise_for_status()
        hits = resp.json().get("result", {}).get("hits", [])
        return [
            {
                "_id": h["_id"],
                "path": h.get("fields", {}).get("path"),
                "text": h.get("fields", {}).get("text"),
                "score": h.get("_score"),
            }
            for h in hits
        ]

    def delete(self, ids: list[str]) -> None:
        if not ids:
            return
        resp = self.client.post(
            self._url(DELETE_PATH), json={"ids": ids, "namespace": self.namespace}
        )
        if resp.status_code != 404:  # missing namespace: nothing to delete
            resp.raise_for_status()

    def delete_all(self) -> None:
        resp = self.client.post(
            self._url(DELETE_PATH), json={"deleteAll": True, "namespace": self.namespace}
        )
        if resp.status_code != 404:  # missing namespace: nothing to delete
            resp.raise_for_status()
