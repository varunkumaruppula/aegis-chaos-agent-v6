from __future__ import annotations

from typing import Any
import httpx
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

MAX_BATCH_CHECKS = 50

FGA_MODEL_JSON: dict[str, Any] = {
    "schema_version": "1.1",
    "type_definitions": [
        {"type": "user", "relations": {}},
        {"type": "agent", "relations": {}},
        {
            "type": "group",
            "relations": {"member": {"this": {}}},
            "metadata": {
                "relations": {
                    "member": {
                        "directly_related_user_types": [
                            {"type": "user"},
                            {"type": "group", "relation": "member"},
                        ]
                    }
                }
            },
        },
        {
            "type": "folder",
            "relations": {
                "viewer": {"this": {}},
                "agent_scope": {"this": {}},
            },
            "metadata": {
                "relations": {
                    "viewer": {
                        "directly_related_user_types": [
                            {"type": "user"},
                            {"type": "group", "relation": "member"},
                        ]
                    },
                    "agent_scope": {"directly_related_user_types": [{"type": "agent"}]},
                }
            },
        },
        {
            "type": "document",
            "relations": {
                "parent": {"this": {}},
                "viewer": {
                    "union": {
                        "child": [
                            {"this": {}},
                            {
                                "tupleToUserset": {
                                    "tupleset": {"relation": "parent"},
                                    "computedUserset": {"relation": "viewer"},
                                }
                            },
                        ]
                    }
                },
                "agent_scope": {
                    "tupleToUserset": {
                        "tupleset": {"relation": "parent"},
                        "computedUserset": {"relation": "agent_scope"},
                    }
                },
            },
            "metadata": {
                "relations": {
                    "parent": {"directly_related_user_types": [{"type": "folder"}]},
                    "viewer": {
                        "directly_related_user_types": [
                            {"type": "user"},
                            {"type": "group", "relation": "member"},
                        ]
                    },
                    "agent_scope": {"directly_related_user_types": []},
                }
            },
        },
        {
            "type": "refund_policy",
            "relations": {
                "initiator": {"this": {}},
                "approver": {"this": {}},
                "executor": {"this": {}},
            },
            "metadata": {
                "relations": {
                    "initiator": {
                        "directly_related_user_types": [
                            {"type": "user"},
                            {"type": "group", "relation": "member"},
                        ]
                    },
                    # v6 (idea 4): every approver has a money limit, checked live against the refund's amount
                    "approver": {
                        "directly_related_user_types": [
                            {"type": "user", "condition": "within_limit"},
                            {"type": "group", "relation": "member", "condition": "within_limit"},
                        ]
                    },
                    "executor": {"directly_related_user_types": [{"type": "agent"}]},
                }
            },
        },
    ],
    "conditions": {
        "within_limit": {
            "name": "within_limit",
            "expression": "amount_cents <= limit_cents",
            "parameters": {
                "amount_cents": {"type_name": "TYPE_NAME_INT"},
                "limit_cents": {"type_name": "TYPE_NAME_INT"},
            },
        }
    },
}


class AuthzUnavailableError(RuntimeError):
    """Fail-closed sentinel raised whenever OpenFGA times out or returns errors."""


class OpenFgaGuard:
    def __init__(self, base_url: str, store_id: str, model_id: str, timeout_s: float = 1.5):
        self.store_id = store_id
        self.model_id = model_id
        self._client = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout_s)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            resp = await self._client.post(path, json=payload)
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            raise AuthzUnavailableError(f"OpenFGA fail-closed on {path}: {exc}") from exc

    async def check_single(self, user: str, relation: str, obj: str, context: dict[str, Any] | None = None) -> bool:
        body: dict[str, Any] = {
            "authorization_model_id": self.model_id,
            "consistency": "HIGHER_CONSISTENCY",
            "tuple_key": {"user": user, "relation": relation, "object": obj},
        }
        if context is not None:
            body["context"] = context
        data = await self._post(f"/stores/{self.store_id}/check", body)
        return data.get("allowed") is True

    async def list_allowed_folders(self, user_id: str, agent_id: str) -> set[str]:
        u_resp = await self._post(
            f"/stores/{self.store_id}/list-objects",
            {
                "authorization_model_id": self.model_id,
                "consistency": "HIGHER_CONSISTENCY",
                "type": "folder",
                "relation": "viewer",
                "user": f"user:{user_id}",
            },
        )
        a_resp = await self._post(
            f"/stores/{self.store_id}/list-objects",
            {
                "authorization_model_id": self.model_id,
                "consistency": "HIGHER_CONSISTENCY",
                "type": "folder",
                "relation": "agent_scope",
                "user": f"agent:{agent_id}",
            },
        )
        u_folders = {o.removeprefix("folder:") for o in u_resp.get("objects", [])}
        a_folders = {o.removeprefix("folder:") for o in a_resp.get("objects", [])}
        return u_folders & a_folders

    async def filter_authorized_doc_ids(
        self, user_id: str, agent_id: str, candidate_doc_ids: list[str]
    ) -> set[str]:
        unique_ids = list(dict.fromkeys(candidate_doc_ids))
        if not unique_ids:
            return set()

        checks: list[dict[str, Any]] = []
        for idx, doc_id in enumerate(unique_ids):
            checks.append({
                "correlation_id": f"u-{idx}",
                "tuple_key": {"user": f"user:{user_id}", "relation": "viewer", "object": f"document:{doc_id}"},
            })
            checks.append({
                "correlation_id": f"a-{idx}",
                "tuple_key": {"user": f"agent:{agent_id}", "relation": "agent_scope", "object": f"document:{doc_id}"},
            })

        merged: dict[str, dict[str, Any]] = {}
        for start in range(0, len(checks), MAX_BATCH_CHECKS):
            data = await self._post(
                f"/stores/{self.store_id}/batch-check",
                {
                    "authorization_model_id": self.model_id,
                    "consistency": "HIGHER_CONSISTENCY",
                    "checks": checks[start : start + MAX_BATCH_CHECKS],
                },
            )
            merged.update(data.get("result", {}))

        allowed: set[str] = set()
        for idx, doc_id in enumerate(unique_ids):
            u_res = merged.get(f"u-{idx}", {})
            a_res = merged.get(f"a-{idx}", {})
            u_ok = u_res.get("allowed") is True and not u_res.get("error", {}).get("message")
            a_ok = a_res.get("allowed") is True and not a_res.get("error", {}).get("message")
            if u_ok and a_ok:
                allowed.add(doc_id)
        return allowed

    async def retrieve_authorized_doc_ids_from_db(
        self, pool: AsyncConnectionPool, user_id: str, agent_id: str, target_k: int = 5
    ) -> list[str]:
        folders = await self.list_allowed_folders(user_id, agent_id)
        if not folders:
            return []

        async with pool.connection() as conn:
            cur = await conn.execute(
                "SELECT doc_id FROM agent.documents "
                "WHERE folder_id = ANY(%s) ORDER BY relevance_score DESC LIMIT %s",
                (sorted(folders), target_k * 2),
            )
            candidates = [r[0] for r in await cur.fetchall()]

        allowed = await self.filter_authorized_doc_ids(user_id, agent_id, candidates)
        return [doc_id for doc_id in candidates if doc_id in allowed][:target_k]

    async def hydrate_authorized_docs_ephemeral(
        self, pool: AsyncConnectionPool, user_id: str, agent_id: str, doc_ids: list[str]
    ) -> list[dict[str, Any]]:
        if not doc_ids:
            return []
        allowed = await self.filter_authorized_doc_ids(user_id, agent_id, doc_ids)
        ordered_allowed = [d for d in doc_ids if d in allowed]
        if not ordered_allowed:
            return []

        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT doc_id, content FROM agent.documents WHERE doc_id = ANY(%s)",
                    (ordered_allowed,),
                )
                rows = {r["doc_id"]: r["content"] for r in await cur.fetchall()}
        return [{"doc_id": d, "content": rows[d]} for d in ordered_allowed if d in rows]
