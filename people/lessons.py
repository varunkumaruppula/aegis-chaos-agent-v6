"""Idea 19: a lesson reaches the AI only after it wins a trial on secret test tickets.

Managers write lessons when they correct the AI (people/review_queue.resolve); a bigger AI can write them too
(exam/teacher.py). Either way a new lesson starts on trial. The trial (exam/teacher.py --from-db) runs the AI twice
on the practice set's test half, which nobody writing lessons ever sees: once with the lessons in use now (the
champion) and once with the new ones added (the challenger). The gate judges both. The challenger wins only if it
gets more right AND loses no more money.

Only the model-risk role can record the result (sql/schema.sql): the agent's own app can write a lesson, but it
cannot switch one on, so an AI or an attacker that controls the app cannot put words into the AI's prompt.
"""
from __future__ import annotations

import json

RULE = "switch on only if the challenger gets more right AND loses no more money on the secret test tickets"


def challenger_wins(champion: dict, challenger: dict) -> bool:
    return challenger["right"] > champion["right"] and challenger["lost"] <= champion["lost"]


async def lessons_in_use(pool, limit: int = 5) -> list[str]:
    async with pool.connection() as conn:
        rows = await (await conn.execute(
            "SELECT summary FROM agent.lessons WHERE status = 'in_use' ORDER BY decided_at DESC, created_at DESC "
            "LIMIT %s", (limit,))).fetchall()
    return [r[0] for r in rows]


def on_trial(conn) -> list[tuple[str, str]]:
    """(lesson_id, summary) for every lesson waiting for its trial. Sync connection, model-risk role."""
    return [(str(r[0]), r[1]) for r in conn.execute(
        "SELECT lesson_id, summary FROM agent.lessons WHERE status = 'on_trial' ORDER BY created_at").fetchall()]


def in_use(conn) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT summary FROM agent.lessons WHERE status = 'in_use' ORDER BY decided_at DESC, created_at DESC").fetchall()]


def record_trial(conn, lesson_ids: list[str], champion: dict, challenger: dict) -> bool:
    """Switches the lessons on, or turns them down, with the numbers that decided it. Model-risk role only."""
    wins = challenger_wins(champion, challenger)
    conn.execute(
        "UPDATE agent.lessons SET status = %s, trial_json = %s, decided_at = now() "
        "WHERE lesson_id = ANY(%s::uuid[]) AND status = 'on_trial'",
        ("in_use" if wins else "turned_down",
         json.dumps({"champion": champion, "challenger": challenger, "rule": RULE}, sort_keys=True), lesson_ids))
    return wins
