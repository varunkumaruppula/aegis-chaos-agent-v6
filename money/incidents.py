"""Incidents (idea 28): when many customers report the same problem, one manager signs once for all of them.

1. Recent tickets are grouped by how alike their words are (word-pair overlap, Jaccard similarity).
2. A group bigger than a few tickets is an incident: a manager reviews it once and signs a bulk mandate on their
   own device: "refund $X to each of these invoices, for this incident, until this time".
3. The gate and the vault accept that one signature for exactly those invoices, once each, and only if the
   total stays within the signer's limit.
4. Engineering hears about it (watch_for_incidents): many people writing the same complaint usually means
   something is broken (a double charge, a bad release). Each group becomes one alert, kept up to date as more
   tickets arrive, and sent once to an optional webhook (AEGIS_ENGINEERING_WEBHOOK). The alert carries only the
   ticket ids and the word pairs most of the group share, never a customer's whole message.
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from collections import Counter
from dataclasses import dataclass
from typing import Any

import httpx
from psycopg_pool import AsyncConnectionPool

from intake.store import ticket_text_in
from trust.shred import CustomerForgotten

_WORD = re.compile(r"[a-z0-9$']+")


def shingles(text: str) -> set[tuple[str, str]]:
    words = _WORD.findall(text.lower())
    return {(a, b) for a, b in zip(words, words[1:], strict=False)}


def jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def cluster(texts: dict[str, str], *, threshold: float = 0.35, min_size: int = 3) -> list[list[str]]:
    """Groups of ticket ids whose texts are alike (union-find over pairs above the threshold)."""
    ids = sorted(texts)
    sh = {i: shingles(texts[i]) for i in ids}
    parent = {i: i for i in ids}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for n, a in enumerate(ids):
        for b in ids[n + 1:]:
            if jaccard(sh[a], sh[b]) >= threshold:
                parent[find(a)] = find(b)
    groups: dict[str, list[str]] = {}
    for i in ids:
        groups.setdefault(find(i), []).append(i)
    return sorted((g for g in groups.values() if len(g) >= min_size), key=len, reverse=True)


@dataclass(frozen=True)
class BulkMandate:
    mandate_id: str
    incident_id: str
    invoice_ids: tuple[str, ...]
    amount_cents: int
    approver_id: str
    expires_epoch: int

    def message(self) -> bytes:
        """The bytes the manager signs. The vault and the gate rebuild exactly these."""
        return json.dumps(["aegis-bulk-v1", self.mandate_id, self.incident_id, sorted(self.invoice_ids),
                           self.amount_cents, self.approver_id, self.expires_epoch], separators=(",", ":")).encode()


def new_bulk_mandate(*, incident_id: str, invoice_ids: list[str], amount_cents: int, approver_id: str,
                     ttl_seconds: int = 3600) -> BulkMandate:
    return BulkMandate(f"bulk_{uuid.uuid4().hex[:12]}", incident_id, tuple(sorted(invoice_ids)), amount_cents,
                       approver_id, int(time.time()) + ttl_seconds)


async def record_bulk_mandate(pool: AsyncConnectionPool, mandate: BulkMandate, signature_hex: str) -> str:
    """Stored as signed. The gate and the vault check the signature themselves, every time it is used."""
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO agent.bulk_mandates (mandate_id, incident_id, invoice_ids, amount_cents, approver_id, "
            "expires_epoch, signature_hex) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (mandate.mandate_id, mandate.incident_id, list(mandate.invoice_ids), mandate.amount_cents,
             mandate.approver_id, mandate.expires_epoch, signature_hex))
        await conn.commit()
    return mandate.mandate_id


def common_word_pairs(texts: list[str], *, share: float = 0.5, limit: int = 6) -> list[str]:
    """Word pairs that at least `share` of the texts contain: what the group is about, without anyone's message."""
    counts = Counter(pair for t in texts for pair in shingles(t))
    need = max(2, int(len(texts) * share + 0.999))
    ranked = sorted(((n, " ".join(pair)) for pair, n in counts.items() if n >= need), key=lambda x: (-x[0], x[1]))
    return [words for _, words in ranked][:limit]  # ties in a fixed order, so the same tickets give the same words


async def _notify(http: httpx.AsyncClient, url: str, alert: dict[str, Any]) -> str:
    try:
        resp = await http.post(url, json=alert, timeout=5.0)
        return "sent" if resp.status_code < 300 else "failed"
    except httpx.HTTPError:
        return "failed"


async def watch_for_incidents(pool: AsyncConnectionPool, *, hours: int = 24, threshold: float = 0.35,
                              min_size: int = 3, webhook_url: str | None = None,
                              http: httpx.AsyncClient | None = None) -> list[dict[str, Any]]:
    """Groups the last `hours` of customer tickets. A group of at least `min_size` that mostly overlaps an open
    alert updates that alert; any other group opens a new one, which is sent to the webhook once.
    Returns the alerts opened or grown this time."""
    webhook_url = webhook_url or os.environ.get("AEGIS_ENGINEERING_WEBHOOK")
    texts: dict[str, str] = {}
    async with pool.connection() as conn:
        ids = [r[0] for r in await (await conn.execute(
            "SELECT ticket_id FROM agent.tickets WHERE channel = 'customer' AND received_at > now() - %s * "
            "interval '1 hour'", (hours,))).fetchall()]
        for ticket_id in ids:
            try:
                texts[ticket_id] = await ticket_text_in(conn, ticket_id)
            except CustomerForgotten:
                continue  # a forgotten customer's words are gone, also from here
        open_alerts = [(r[0], set(r[1])) for r in await (await conn.execute(
            "SELECT alert_id, ticket_ids FROM agent.engineering_alerts WHERE status = 'OPEN'")).fetchall()]
    changed = []
    for group in cluster(texts, threshold=threshold, min_size=min_size):
        members = set(group)
        words = common_word_pairs([texts[t] for t in group])
        same = next((a for a in open_alerts if len(members & a[1]) * 2 >= len(a[1])), None)
        async with pool.connection() as conn:
            if same is not None:
                alert_id, before = same
                if members <= before:
                    continue
                every = sorted(members | before)
                await conn.execute("UPDATE agent.engineering_alerts SET ticket_ids = %s, size = %s, common_words = %s, "
                                   "last_seen = now() WHERE alert_id = %s", (every, len(every), "; ".join(words), alert_id))
                changed.append({"alert_id": alert_id, "size": len(every), "common_words": words, "new": False})
            else:
                alert_id = f"eng_{uuid.uuid4().hex[:12]}"
                await conn.execute("INSERT INTO agent.engineering_alerts (alert_id, ticket_ids, size, common_words) "
                                   "VALUES (%s, %s, %s, %s)", (alert_id, sorted(members), len(members), "; ".join(words)))
                alert = {"alert_id": alert_id, "size": len(members), "common_words": words, "new": True}
                if webhook_url:
                    owned = http is None
                    client = http or httpx.AsyncClient()
                    try:
                        status = await _notify(client, webhook_url, {k: v for k, v in alert.items() if k != "new"})
                    finally:
                        if owned:
                            await client.aclose()
                    await conn.execute("UPDATE agent.engineering_alerts SET notified = %s WHERE alert_id = %s",
                                       (status, alert_id))
                    alert["notified"] = status
                changed.append(alert)
                open_alerts.append((alert_id, members))
            await conn.commit()
    return changed
