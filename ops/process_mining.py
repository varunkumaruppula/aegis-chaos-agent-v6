"""Process mining on the audit log (idea 36), with PM4Py.

The audit log is already an event log: each dispute is a case, each entry an activity with a time. PM4Py draws
the process as it really ran (a directly-follows map) and the checks below look for runs that break the
expected order: money marked paid without having been queued, or a person-approved refund with no approval
before it. On a healthy log there are none; an auditor can run this on any copy of the log.
"""
from __future__ import annotations

import json
from typing import Any

import pandas as pd
import pm4py

PAID = {"OUTBOX_COMMITTED", "OUTBOX_BANK_PENDING", "OUTBOX_COMMITTED_BY_BANK_EVENT"}


def event_log(rows: list[tuple[str, str, Any, str]]) -> pd.DataFrame:
    """rows: (stream_id, event_type, created_at, payload_json), as stored in agent.audit_ledger."""
    df = pd.DataFrame(rows, columns=["case:concept:name", "concept:name", "time:timestamp", "payload"])
    df["time:timestamp"] = pd.to_datetime(df["time:timestamp"], utc=True)
    return df.sort_values(["case:concept:name", "time:timestamp"], kind="stable").reset_index(drop=True)


def process_map(df: pd.DataFrame) -> dict[str, Any]:
    dfg, start, end = pm4py.discover_dfg(df)
    return {"edges": {f"{a} -> {b}": n for (a, b), n in sorted(dfg.items())}, "starts": dict(start), "ends": dict(end)}


def order_problems(df: pd.DataFrame) -> list[str]:
    problems = []
    for case, events in df.groupby("case:concept:name", sort=True):
        queued = set()
        approvals = 0
        for _, ev in events.iterrows():
            payload = json.loads(ev["payload"])
            if ev["concept:name"] == "APPROVAL_RECORDED":
                approvals += 1
            elif ev["concept:name"] == "OUTBOX_ENQUEUED":
                queued.add(payload.get("outbox_id"))
                if str(payload.get("decision_code", "")).startswith("approved_by") and not payload.get(
                        "bulk_mandate_id") and approvals == 0:
                    problems.append(f"{case}: a person-approved refund with no approval recorded before it")
            elif ev["concept:name"] in PAID and payload.get("id") not in queued:
                problems.append(f"{case}: {ev['concept:name']} for a refund that was never queued")
    return problems
