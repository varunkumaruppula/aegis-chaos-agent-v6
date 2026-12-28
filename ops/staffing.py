"""How many people the person queue needs (Erlang C, the standard call-centre formula).

Everything the agent does not pay goes to a person. With the share of tickets that go to people (from the exam)
and how long a review takes, this says how many reviewers keep, say, 80% of reviews starting within 15 minutes.
Erlang C assumes tickets arrive at random (Poisson) and reviews take random times around an average: a planning
estimate, not a promise.
"""
from __future__ import annotations

import math


def erlang_c(agents: int, traffic: float) -> float:
    """Probability that a ticket has to wait, with `agents` reviewers and `traffic` Erlangs of work."""
    if agents <= traffic:
        return 1.0
    b = 1.0  # Erlang B by its stable recursion, then converted to Erlang C
    for n in range(1, agents + 1):
        b = traffic * b / (n + traffic * b)
    return agents * b / (agents - traffic * (1 - b))


def erlang_c_direct(agents: int, traffic: float) -> float:
    """The textbook formula, used by the tests to check the recursion above."""
    if agents <= traffic:
        return 1.0
    top = traffic**agents / math.factorial(agents) * agents / (agents - traffic)
    return top / (sum(traffic**k / math.factorial(k) for k in range(agents)) + top)


def service_level(agents: int, per_hour: float, minutes_each: float, within_minutes: float) -> float:
    traffic = per_hour * minutes_each / 60
    if agents <= traffic:
        return 0.0
    return 1 - erlang_c(agents, traffic) * math.exp(-(agents - traffic) * within_minutes / minutes_each)


def people_needed(per_hour: float, minutes_each: float, *, within_minutes: float = 15, goal: float = 0.8) -> int:
    agents = max(1, math.ceil(per_hour * minutes_each / 60))
    while service_level(agents, per_hour, minutes_each, within_minutes) < goal:
        agents += 1
    return agents


def plan(tickets_per_hour: float, share_to_people: float, minutes_each: float, **kw) -> dict[str, float | int]:
    to_people = tickets_per_hour * share_to_people
    n = people_needed(to_people, minutes_each, **kw)
    return {"tickets_per_hour": tickets_per_hour, "to_people_per_hour": round(to_people, 1), "reviewers": n,
            "service_level": round(service_level(n, to_people, minutes_each, kw.get("within_minutes", 15)), 3)}
