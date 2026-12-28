"""The unplug switch and drill (idea 32): take the AI out on purpose and watch what the rest of the system does.

Real outages are rare, so the path the agent takes without its AI is the least practised one. A drill flips a
switch for a set time; while it is on, the agent treats the AI as down, exactly as in an outage: with the
rules-only path it pays only the one plain case (ai/rules_only.py) and sends everything else to a person. The same
switch is the off button for a real incident ("the model is behaving oddly, stop it now").

Only the model risk role can turn the switch; the agent can read it and cannot change it (sql/schema.sql). Every
drill is recorded, and drill_report() says what happened during it, from the decision log.
"""
from __future__ import annotations

import uuid
from typing import Any

from psycopg_pool import AsyncConnectionPool

FLAG = "ai_unplugged"


async def ai_unplugged(pool: AsyncConnectionPool) -> bool:
    async with pool.connection() as conn:
        row = await (await conn.execute("SELECT 1 FROM agent.runtime_flags WHERE flag = %s AND until > now()",
                                        (FLAG,))).fetchone()
    return row is not None


def unplug(model_risk_conn, *, minutes: int, reason: str, kind: str = "drill") -> str:
    """Turns the switch on for `minutes`. `model_risk_conn` is a sync connection as the model_risk role."""
    drill_id = f"drill_{uuid.uuid4().hex[:10]}"
    with model_risk_conn.transaction():
        model_risk_conn.execute("INSERT INTO agent.drills (drill_id, kind, until, reason) VALUES "
                                "(%s, %s, now() + make_interval(mins => %s), %s)", (drill_id, kind, minutes, reason))
        model_risk_conn.execute(
            "INSERT INTO agent.runtime_flags (flag, until, reason) VALUES (%s, now() + make_interval(mins => %s), %s) "
            "ON CONFLICT (flag) DO UPDATE SET until = EXCLUDED.until, reason = EXCLUDED.reason, set_by = current_user, "
            "set_at = now()", (FLAG, minutes, f"{drill_id}: {reason}"))
    return drill_id


def plug_back(model_risk_conn, drill_id: str) -> None:
    with model_risk_conn.transaction():
        model_risk_conn.execute("UPDATE agent.runtime_flags SET until = now() WHERE flag = %s", (FLAG,))
        model_risk_conn.execute("UPDATE agent.drills SET ended_at = now() WHERE drill_id = %s AND ended_at IS NULL",
                                (drill_id,))


def drill_report(conn, drill_id: str) -> dict[str, Any]:
    """What the agent did while the AI was out: from the decision log, ids and counts only."""
    started, until, ended = conn.execute("SELECT started_at, until, ended_at FROM agent.drills WHERE drill_id = %s",
                                         (drill_id,)).fetchone()
    rows = conn.execute("SELECT route, model, reason, amount_cents FROM agent.decisions WHERE mode = 'live' AND "
                        "decided_at BETWEEN %s AND %s", (started, ended or until)).fetchall()
    return {"drill_id": drill_id, "cases": len(rows),
            "paid_by_rules_only": sum(1 for r in rows if r[0] == "paid" and r[1] == "rules-only"),
            "paid_cents": sum(r[3] for r in rows if r[0] == "paid"),
            "paid_by_the_ai": sum(1 for r in rows if r[0] == "paid" and r[1] != "rules-only"),
            "to_a_person": sum(1 for r in rows if r[0] == "person"),
            "to_a_person_because_ai_down": sum(1 for r in rows if r[0] == "person" and r[2] == "ai_unavailable")}
