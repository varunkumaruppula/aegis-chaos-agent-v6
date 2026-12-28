"""The control room (idea 10): one page for the person on duty. Is money moving safely, and what needs a person now?

It reads the database (read-only queries) and the vault's /limits, and writes one self-contained HTML page: today's
cases by where they went, the money the AI can still move on its own against the vault's limits, the brake, what
waits for people, whether the records can be trusted (audit log, witness, reconciliation with the bank), and which
model and prompt are deciding. It shows ids, amounts and reason codes only: never ticket text or names.

    python3 ops/control_room.py --out results/control_room.html
The agent's own traces use the OpenTelemetry gen_ai.* names, so any OTel backend can show the same numbers live.
"""
from __future__ import annotations

import html
import json
from datetime import datetime, timezone
from typing import Any

import httpx

PLAIN = {  # reason codes in plain words
    "ai_asked_for_a_person": "the AI asked for a person", "ai_found_nothing_owed": "the AI found nothing owed",
    "ai_not_sure": "the AI was not sure", "ai_unavailable": "the AI was down", "two_models_disagree": "two AIs disagreed",
    "shadow_mode": "shadow mode (watch only)", "invoice_not_found": "invoice not found", "vault_refused": "the vault refused",
    "policy_passed": "rules passed", "amount_not_written_in_ticket": "amount not written in the ticket",
    "asks_more_than_bill": "asks for more than the bill", "brake_engaged": "the brake was on",
    "ticket_hints_not_all_owed": "the ticket hints that not all is owed",
}


TRICKS = {  # what stopped a trick or a mistake before any money moved, in plain words
    "asks_more_than_bill": "asked for more than the bill (sent to a manager)",
    "amount_not_written_in_ticket": "an amount the customer never wrote (sent to a manager)",
    "exceeds_invoice_balance": "more than is left on the invoice (refused)",
    "open_bank_dispute": "the card's bank already has a dispute (refused)",
    "flood_guard": "too many tickets from one customer (held)",
    "photo_needs_a_person": "a photo used before or edited (sent to a person)",
    "photo_failed": "the fresh photo did not check out (sent to a person)",
    "velocity_cap_exceeded": "the hourly budget was used up (refused)",
    "ticket_hints_not_all_owed": "the ticket hints that only part, or nothing, is owed (sent to a person)",
}


def _plain(code: str | None) -> str:
    if not code:
        return ""
    if code.startswith("vault_refused: "):
        return "the vault refused it (" + code[len("vault_refused: "):].removeprefix("vault refused: ").replace("_", " ") + ")"
    for prefix in ("gate_refused: ", "flood_guard: "):
        if code.startswith(prefix):
            return ("the rules said no: " if prefix.startswith("gate") else "flood guard: ") + _plain(code[len(prefix):])
    return PLAIN.get(code, code.replace("_", " "))


def _money(cents: int | None) -> str:
    cents = int(cents or 0)
    return f"${cents / 100:,.2f}" if cents % 100 else f"${cents // 100:,}"


def _ago(then: datetime | None, now: datetime) -> str:
    if then is None:
        return "never"
    minutes = int((now - then).total_seconds() // 60)
    if minutes < 1:
        return "just now"
    if minutes < 90:
        return f"{minutes} min ago"
    return f"{minutes // 60} h ago" if minutes < 48 * 60 else f"{minutes // 1440} days ago"


def gather(conn, vault_url: str | None, now: datetime | None = None) -> dict[str, Any]:
    """Everything the page shows, from read-only queries. `conn` is a sync psycopg connection."""
    now = now or datetime.now(timezone.utc)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    q = lambda sql, *a: conn.execute(sql, a).fetchall()  # noqa: E731
    d: dict[str, Any] = {"now": now}
    # Where each of today's cases went. An approved automatic refund counts as paid only once the bank confirmed
    # it; one the vault or the bank refused afterwards was handed to a person, and is counted there.
    rows = q("SELECT d.route, o.status, count(*), COALESCE(sum(d.amount_cents), 0) FROM agent.decisions d "
             "LEFT JOIN agent.refund_outbox o ON o.id = d.outbox_id WHERE d.decided_at >= %s AND d.mode = 'live' "
             "GROUP BY 1, 2", start)
    routes: dict[str, tuple[int, int]] = {}
    d["stopped_after_approval"], d["on_the_way"] = (0, 0), (0, 0)
    for route, status, n, cents in rows:
        bucket = route
        if route == "paid" and status == "FAILED_TERMINAL":
            bucket, d["stopped_after_approval"] = "person", (d["stopped_after_approval"][0] + int(n),
                                                             d["stopped_after_approval"][1] + int(cents))
            cents = 0
        elif route == "paid" and status != "COMMITTED":
            d["on_the_way"] = (d["on_the_way"][0] + int(n), d["on_the_way"][1] + int(cents))
        old_n, old_c = routes.get(bucket, (0, 0))
        routes[bucket] = (old_n + int(n), old_c + int(cents))
    d["routes"] = routes
    d["models"] = q("SELECT model, prompt_version, count(*) FROM agent.decisions WHERE decided_at >= %s "
                    "AND mode = 'live' GROUP BY 1, 2 ORDER BY 3 DESC", start)
    d["recent"] = q("SELECT d.decided_at, d.dispute_id, d.route, d.amount_cents, d.reason, o.status "
                    "FROM agent.decisions d LEFT JOIN agent.refund_outbox o ON o.id = d.outbox_id "
                    "WHERE d.mode = 'live' ORDER BY d.decision_id DESC LIMIT 12")
    d["not_live"] = dict(q("SELECT mode, count(*) FROM agent.decisions WHERE decided_at >= %s AND mode <> 'live' "
                           "GROUP BY 1", start))
    # What the safeguards caught today: tricks stopped before money moved, by what stopped them.
    tricks = q("SELECT reason, count(*) FROM agent.decisions WHERE decided_at >= %s AND mode = 'live' AND reason IS NOT "
               "NULL GROUP BY 1", start)
    tricks += q("SELECT facts_json::json->>'why_a_person', count(*) FROM agent.approval_requests WHERE created_at >= %s "
                "AND NOT is_drill GROUP BY 1", start)
    caught: dict[str, int] = {}
    for reason, n in tricks:
        for key, words in TRICKS.items():
            if reason and key in reason:
                caught[words] = caught.get(words, 0) + int(n)
    d["tricks"] = caught
    # Honest refunds the AI did not pay, that a person then paid: the price of the AI's caution.
    d["missed"] = q("SELECT count(*), COALESCE(sum(substring(resolution from 'paid ([0-9]+)')::int), 0) FROM "
                    "agent.review_queue WHERE status = 'RESOLVED' AND resolution LIKE 'paid %%' AND split_part(reason, "
                    "':', 1) IN ('ai_found_nothing_owed', 'ai_asked_for_a_person', 'ai_not_sure', 'ai_unavailable', "
                    "'two_models_disagree', 'shadow_mode', 'customer_answer')")[0]
    # The checks that run by themselves (ops/scheduler.py), and what they found.
    d["jobs"] = q("SELECT job, last_finished, last_ok, failures FROM agent.job_runs ORDER BY job")
    d["regz"] = dict(q("SELECT a.kind, count(*) FROM agent.regz_alarms a JOIN agent.billing_error_notices n USING "
                       "(notice_id) WHERE n.resolved_on IS NULL GROUP BY 1"))
    d["mystery"] = q("SELECT count(*), count(*) FILTER (WHERE would_pay_cents = owed_cents), count(*) FILTER (WHERE "
                     "would_pay_cents > owed_cents) FROM agent.mystery_shoppers WHERE run_on > current_date - 30")[0]
    d["eng_alerts"] = q("SELECT count(*), COALESCE(max(size), 0) FROM agent.engineering_alerts WHERE status = 'OPEN'")[0]
    d["drill"] = (q("SELECT d.drill_id, d.kind, d.started_at, COALESCE(d.ended_at, d.until), f.until > now() FROM "
                    "agent.drills d LEFT JOIN agent.runtime_flags f ON f.flag = 'ai_unplugged' "
                    "ORDER BY d.started_at DESC LIMIT 1") or [None])[0]
    d["questions"] = dict(q("SELECT COALESCE(verdict, 'waiting'), count(*) FROM agent.customer_questions "
                            "WHERE asked_at >= %s GROUP BY 1", start))
    d["queue"] = q("SELECT reason, count(*), min(created_at) FROM agent.review_queue WHERE status = 'OPEN' "
                   "GROUP BY reason ORDER BY 2 DESC, 1")
    d["held"] = q("SELECT count(*) FROM agent.review_queue WHERE status = 'HELD_BY_FLOOD_GUARD'")[0][0]
    d["requests"] = {(s, bool(drill)): int(n) for s, drill, n in q(
        "SELECT status, is_drill, count(*) FROM agent.approval_requests GROUP BY 1, 2")}
    d["waiting_for_a_manager"] = q("SELECT count(*) FROM agent.approval_requests WHERE status = 'OPEN' "
                                   "AND NOT is_drill AND created_at >= %s", start)[0][0]
    d["brakes"] = q("SELECT scope, engaged_at, reason, released_by, released_at FROM agent.brakes ORDER BY scope")
    d["audit_entries"] = q("SELECT count(*) FROM agent.audit_ledger")[0][0]
    d["checkpoint"] = (q("SELECT tree_size, created_at FROM agent.audit_checkpoints ORDER BY tree_size DESC LIMIT 1")
                       or [None])[0]
    rec = q("SELECT ran_at, report_json FROM agent.reconciliation_runs ORDER BY ran_at DESC LIMIT 1")
    d["reconciliation"] = (rec[0][0], json.loads(rec[0][1])) if rec else None
    d["lessons"] = {s: int(n) for s, n in q("SELECT status, count(*) FROM agent.lessons GROUP BY 1")}
    d["appeals"] = q("SELECT count(*) FILTER (WHERE resolved_at IS NOT NULL), count(*) FILTER (WHERE overturned) "
                     "FROM agent.appeals")[0]
    d["held_money"] = q("SELECT COALESCE(sum(amount_cents), 0), count(*) FROM agent.ledger_transfers "
                        "WHERE state = 'PENDING'")[0]
    d["limits"] = None
    if vault_url:
        try:
            d["limits"] = httpx.get(f"{vault_url}/limits", timeout=5.0).raise_for_status().json()
        except httpx.HTTPError as exc:
            d["limits_error"] = f"the vault did not answer ({type(exc).__name__})"
    return d


ICONS = {  # status never by colour alone: each comes with its icon and its words
    "good": '<svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="7" fill="var(--good)"/>'
            '<path d="M4.5 8.3l2.2 2.2 4.8-4.9" stroke="#fff" stroke-width="1.8" fill="none"/></svg>',
    "warning": '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 1.5l7 12.5H1z" fill="var(--warning)"/>'
               '<path d="M8 6v4M8 11.6v.9" stroke="#0b0b0b" stroke-width="1.6"/></svg>',
    "critical": '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M5 1h6l4 4v6l-4 4H5l-4-4V5z" '
                'fill="var(--critical)"/><path d="M5.5 5.5l5 5M10.5 5.5l-5 5" stroke="#fff" stroke-width="1.8"/></svg>',
}

CSS = """
:root{color-scheme:light;--page:#f9f9f9;--surface:#ffffff;--ink:#191919;--ink-2:#666666;--rule:#e7e7e7;
--axis:#c2c2c2;--s1:#257de0;--s2:#f47230;--s3:#00b894;--good:#0aac23;--warning:#fbb315;--critical:#dc3c3d}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme=light])){color-scheme:dark;--page:#0b0b0b;
--surface:#191919;--ink:#efefef;--ink-2:#9c9c9c;--rule:#303030;--axis:#474747;--s1:#338ced;--s2:#e76624;--s3:#00a888}}
:root[data-theme=dark]{color-scheme:dark;--page:#0b0b0b;--surface:#191919;--ink:#efefef;--ink-2:#9c9c9c;
--rule:#303030;--axis:#474747;--s1:#338ced;--s2:#e76624;--s3:#00a888}
@media (prefers-reduced-motion:reduce){*,*::before,*::after{animation:none!important;transition:none!important}}
*{box-sizing:border-box}
body{margin:0;background:var(--page);color:var(--ink);font:15px/1.5 -apple-system,"Segoe UI",Roboto,
"Helvetica Neue",Arial,sans-serif;font-variant-numeric:tabular-nums}
main{max-width:960px;margin:0 auto;padding:32px 24px 56px;background:var(--surface);min-height:100vh}
header{display:flex;justify-content:space-between;align-items:baseline;gap:16px;flex-wrap:wrap}
h1{font-size:28px;line-height:1.2;margin:0;font-weight:700;letter-spacing:-.01em}
.when{color:var(--ink-2);font-size:13px}
.headline{display:flex;gap:10px;align-items:flex-start;margin:20px 0 8px;font-size:18px;line-height:1.4}
.headline svg{width:22px;height:22px;flex:none;margin-top:2px}
section{border-top:1px solid var(--rule);padding:22px 0 6px}
h2{font-size:17px;margin:0 0 12px;font-weight:650}
p{margin:0 0 10px;max-width:72ch}
.muted{color:var(--ink-2)}
.legend{display:flex;gap:18px;flex-wrap:wrap;margin:10px 0 0;padding:0;list-style:none;font-size:13px;color:var(--ink-2)}
.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:6px;vertical-align:-1px}
.rail{display:grid;grid-template-columns:7.5em 1fr 12em;gap:14px;align-items:center;margin:10px 0}
.rail .label{font-weight:600}
.rail .value{text-align:right}
.status{display:inline-flex;gap:6px;align-items:center}
.status svg{width:15px;height:15px}
table{border-collapse:collapse;width:100%;font-size:14px}
th{text-align:left;font-weight:600;color:var(--ink-2);border-bottom:1px solid var(--axis);padding:6px 10px 6px 0}
td{border-bottom:1px solid var(--rule);padding:7px 10px 7px 0;vertical-align:top}
td.num,th.num{text-align:right}
table+p{margin-top:14px}
dl{display:grid;grid-template-columns:13em 1fr;gap:6px 16px;margin:0}
dt{color:var(--ink-2)} dd{margin:0}
footer{border-top:1px solid var(--rule);margin-top:24px;padding-top:12px;font-size:13px;color:var(--ink-2)}
@media (max-width:640px){.rail{grid-template-columns:1fr}.rail .value{text-align:left}dl{grid-template-columns:1fr}}
"""

ROUTES = (("paid", "Paid automatically", "--s1"), ("manager", "Waiting for or signed by a manager", "--s2"),
          ("person", "With a person", "--s3"))


def _route_bar(routes: dict[str, tuple[int, int]]) -> str:
    total = sum(n for n, _ in routes.values())
    if not total:
        return '<p class="muted">No cases yet today.</p>'
    width, x, parts, labels = 900, 0.0, [], []
    for key, name, var in ROUTES:
        n = routes.get(key, (0, 0))[0]
        if not n:
            continue
        w = width * n / total
        gap = 2 if x + w < width - 0.5 else 0  # a 2px surface gap between segments
        parts.append(f'<rect x="{x:.1f}" y="0" width="{max(w - gap, 1):.1f}" height="28" rx="2" fill="var({var})">'
                     f'<title>{html.escape(name)}: {n} of {total}</title></rect>')
        if w >= 70:
            labels.append(f'<text x="{x + 8:.1f}" y="19" fill="#fff" font-size="13" font-weight="600">{n}</text>')
        x += w
    legend = "".join(f'<li><i style="background:var({var})"></i>{html.escape(name)}: '
                     f'{routes.get(key, (0, 0))[0]}</li>' for key, name, var in ROUTES)
    return (f'<svg viewBox="0 0 {width} 28" width="100%" role="img" aria-label="Today\'s {total} cases by where '
            f'they went">{"".join(parts)}{"".join(labels)}</svg><ul class="legend">{legend}</ul>')


def _limit_rail(label: str, used: int, limit: int) -> str:
    share = min(used / limit, 1.0) if limit else 0.0
    ticks = "".join(f'<line x1="{600 * t / limit:.1f}" y1="14" x2="{600 * t / limit:.1f}" y2="18" stroke="var(--axis)"/>'
                    for t in range(10_000 * (1 if limit <= 200_000 else 5), limit, 10_000 * (1 if limit <= 200_000 else 5)))
    level = "critical" if share >= 1 else "warning" if share >= 0.8 else None
    fill = "var(--warning)" if level == "warning" else "var(--critical)" if level == "critical" else "var(--s1)"
    note = (f' <span class="status">{ICONS[level]}{"limit reached" if level == "critical" else "near the limit"}</span>'
            if level else "")
    return (f'<div class="rail"><span class="label">{html.escape(label)}</span>'
            f'<svg viewBox="0 0 606 18" width="100%" role="img" aria-label="{html.escape(label)}: {_money(used)} '
            f'of {_money(limit)}"><rect x="0" y="3" width="600" height="10" rx="2" fill="var(--rule)"/>'
            f'<rect x="0" y="3" width="{600 * share:.1f}" height="10" rx="2" fill="{fill}"/>{ticks}'
            f'<rect x="600" y="0" width="3" height="18" fill="var(--ink)"><title>The vault stops here</title></rect>'
            f'</svg><span class="value">{_money(used)} of {_money(limit)}{note}</span></div>')


def _after_approval(d: dict[str, Any]) -> str:
    bits = []
    if d["on_the_way"][0]:
        bits.append(f"{d['on_the_way'][0]} of them ({_money(d['on_the_way'][1])}) not yet confirmed by the bank")
    if d["stopped_after_approval"][0]:
        n, cents = d["stopped_after_approval"]
        bits.append(f"{n} more ({_money(cents)}) passed the rules but {'was' if n == 1 else 'were'} then refused by "
                    f"the vault or the bank, and {'is' if n == 1 else 'are'} now with a person")
    return ("; " + "; ".join(bits)) if bits else ""


def render(d: dict[str, Any]) -> str:
    now: datetime = d["now"]
    routes = dict(d["routes"])  # finished cases, plus the ones still waiting for a manager's signature
    signed_n, signed_c = routes.get("manager", (0, 0))
    routes["manager"] = (signed_n + int(d["waiting_for_a_manager"]), signed_c)
    total = sum(n for n, _ in routes.values())
    waiting = sum(int(n) for _, n, _ in d["queue"])
    engaged = [b for b in d["brakes"] if b[4] is None or b[4] < b[1]]
    alarms = len(d["reconciliation"][1].get("alarms", [])) if d["reconciliation"] else 0
    limits = d.get("limits")
    near = limits is not None and (limits["hour_cents"] >= 0.8 * limits["hour_limit_cents"]
                                   or limits["day_cents"] >= 0.8 * limits["day_limit_cents"])
    if engaged:
        level, line = "critical", "The brake is on: the AI cannot pay anything on its own until a person releases it."
    elif alarms or near or waiting or d["waiting_for_a_manager"] or d.get("limits_error"):
        bits = []
        if waiting:
            bits.append(f"{waiting} case{'s' if waiting != 1 else ''} wait{'' if waiting != 1 else 's'} for a person")
        if d["waiting_for_a_manager"]:
            n = int(d["waiting_for_a_manager"])
            bits.append(f"{n} refund{'s' if n != 1 else ''} wait{'' if n != 1 else 's'} for a manager's signature")
        if alarms:
            bits.append(f"the bank check found {alarms} mismatch{'es' if alarms != 1 else ''}")
        if near:
            bits.append("the AI is near its money limit")
        if d.get("limits_error"):
            bits.append(d["limits_error"])
        joined = "; ".join(bits)
        level, line = "warning", joined[:1].upper() + joined[1:] + ". The brake is off."
    else:
        level, line = "good", "Nothing needs you right now. Money limits are fine and the brake is off."

    paid_n, paid_c = routes.get("paid", (0, 0))
    out = [f"<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" "
           f"content=\"width=device-width,initial-scale=1\"><title>Refund control room</title>"
           f"<meta name=\"claude:search\" content=\"A read-only operations page for a refund team supervising an "
           f"AI agent: today's cases by where they went, the money the AI may still move against its limits, what "
           f"waits for people, what the safeguards caught, the checks that run by themselves, and whether the "
           f"records can be trusted. Ruled tables and simple bars, like a ledger sheet.\"><style>{CSS}</style>"
           f"</head><body><main><header><h1>Refund control room</h1><span class=\"when\">Snapshot taken "
           f"{now:%d %b %Y, %H:%M} UTC</span></header>",
           f'<p class="headline">{ICONS[level]}<span>{html.escape(line)}</span></p>',
           f"<section><h2>Today's cases ({total})</h2><p class=\"muted\">{paid_n} paid automatically, "
           f"{_money(paid_c)} in all{_after_approval(d)}. Every other case went to a manager or a person; nothing "
           f"is ever dropped.</p>{_route_bar(routes)}</section>"]

    out.append("<section><h2>Money the AI can move on its own</h2>")
    if limits:
        out.append(_limit_rail("Last hour", limits["hour_cents"], limits["hour_limit_cents"]))
        out.append(_limit_rail("Last 24 hours", limits["day_cents"], limits["day_limit_cents"]))
        out.append(f'<p class="muted">The vault, not the AI, keeps these limits: at most '
                   f'{_money(limits["per_refund_cents"])} per refund without a manager, and it signs nothing past '
                   f'the line. Bigger refunds need one manager; above $1,500, two.</p>')
    else:
        out.append(f'<p><span class="status">{ICONS["warning"]}{html.escape(d.get("limits_error", "no vault address given"))}'
                   f'</span></p>')
    held_cents, held_n = d["held_money"]
    out.append(f"<p>Held in the ledger, not yet confirmed by the bank: {_money(held_cents)} in {held_n} "
               f"refund{'s' if held_n != 1 else ''}.</p>")
    if d["brakes"]:
        rows = "".join(
            f"<tr><td>{html.escape(s)}</td><td>{'on' if (r_at is None or r_at < e_at) else 'off'}</td>"
            f"<td>{html.escape(_plain(why))}</td><td>{html.escape(by or '')} {_ago(r_at, now) if r_at else ''}</td></tr>"
            for s, e_at, why, by, r_at in d["brakes"])
        out.append(f"<table><thead><tr><th>Brake</th><th>State</th><th>Why it went on</th><th>Released</th></tr>"
                   f"</thead><tbody>{rows}</tbody></table>")
    else:
        out.append('<p class="muted">The brake has never gone on.</p>')
    out.append("</section>")

    out.append("<section><h2>Waiting for people</h2>")
    if d["queue"]:
        rows = "".join(f"<tr><td>{html.escape(_plain(r))}</td><td class=\"num\">{n}</td><td>{_ago(t, now)}</td></tr>"
                       for r, n, t in d["queue"])
        out.append(f"<table><thead><tr><th>Why it needs a person</th><th class=\"num\">Cases</th><th>Oldest</th></tr>"
                   f"</thead><tbody>{rows}</tbody></table>")
    else:
        out.append("<p>No open cases.</p>")
    req = d["requests"]
    open_requests = req.get(("OPEN", False), 0)
    caught, failed = req.get(("DRILL_CAUGHT", True), 0), req.get(("DRILL_FAILED", True), 0)
    resolved, overturned = d["appeals"]
    out.append(f"<p>Manager sign-offs waiting: {open_requests}. Practice checks (fake requests that must be refused): "
               f"{caught} caught, {failed} missed. Appeals: {overturned} of {resolved} decided were overturned. "
               f"Held by the flood guard: {d['held']}.</p></section>")

    out.append("<section><h2>Can the records be trusted?</h2><dl>")
    cp = d["checkpoint"]
    out.append(f"<dt>Audit log</dt><dd>{d['audit_entries']} entries, each chained to the one before and signed "
               f"twice (Ed25519 and the post-quantum ML-DSA)</dd>")
    out.append("<dt>Outside witness</dt><dd>" + (f"co-signed the first {cp[0]} entries, {_ago(cp[1], now)}"
                                                 if cp else "no checkpoint yet") + "</dd>")
    if d["reconciliation"]:
        ran, rep = d["reconciliation"]
        out.append(f"<dt>Check against the bank</dt><dd>ran {_ago(ran, now)}: {alarms} alarm{'s' if alarms != 1 else ''}"
                   f" (books and bank agree); {len(rep.get('settled_as_paid', []))} late answers settled, "
                   f"{len(rep.get('sent_again', []))} refunds sent again</dd>")
    else:
        out.append("<dt>Check against the bank</dt><dd>not run yet today</dd>")
    out.append("</dl></section>")

    out.append("<section><h2>What the safeguards caught today</h2>")
    if d["tricks"]:
        rows = "".join(f"<tr><td>{html.escape(w)}</td><td class=\"num\">{n}</td></tr>"
                       for w, n in sorted(d["tricks"].items(), key=lambda kv: -kv[1]))
        out.append(f"<table><thead><tr><th>Stopped before money moved</th><th class=\"num\">Cases</th></tr></thead>"
                   f"<tbody>{rows}</tbody></table>")
    else:
        out.append("<p>No tricks or mistakes stopped today.</p>")
    missed_n, missed_c = d["missed"]
    out.append(f"<p>Honest refunds the AI did not pay and a person then paid: {missed_n}, {_money(missed_c)} in all. "
               f"That is the price of the AI's caution; appeals overturned: {d['appeals'][1]}.</p>")
    if d["not_live"]:
        out.append("<p class=\"muted\">Not counted above: " + ", ".join(
            f"{n} {'test tickets (mystery shoppers)' if m == 'mystery' else 'watch-only cases (shadow mode)'}"
            for m, n in sorted(d["not_live"].items())) + ".</p>")
    out.append("</section>")

    out.append("<section><h2>Checks that run by themselves</h2>")
    if d["jobs"]:
        rows = "".join(f"<tr><td>{html.escape(j.replace('_', ' '))}</td><td>{_ago(t, now)}</td>"
                       f"<td>{'ok' if ok else 'failed'}</td><td class=\"num\">{f}</td></tr>"
                       for j, t, ok, f in d["jobs"])
        out.append(f"<table><thead><tr><th>Job</th><th>Last run</th><th>Result</th><th class=\"num\">Failures</th></tr>"
                   f"</thead><tbody>{rows}</tbody></table>")
    else:
        out.append("<p>The scheduler has not run yet.</p>")
    late = d["regz"].get("acknowledge_late", 0) + d["regz"].get("resolve_late", 0)
    soon = d["regz"].get("acknowledge_soon", 0) + d["regz"].get("resolve_soon", 0)
    m_n, m_right, m_over = d["mystery"]
    e_n, e_big = d["eng_alerts"]
    out.append(f"<p>Billing-error deadlines (Regulation Z): {late} missed, {soon} due soon. Mystery shoppers in the "
               f"last 30 days: {m_right} of {m_n} right, {m_over} would have overpaid. Engineering alerts open: "
               f"{e_n}{f' (largest: {e_big} customers with the same complaint)' if e_n else ''}.</p>")
    if d["drill"]:
        drill_id, kind, started, _until, on = d["drill"]
        out.append(f"<p>Last unplug {'drill' if kind == 'drill' else 'incident'}: {html.escape(drill_id)}, started "
                   f"{_ago(started, now)}; the AI is {'UNPLUGGED now' if on else 'plugged in'}.</p>")
    else:
        out.append("<p>No unplug drill yet: the path without the AI has not been practised.</p>")
    if d["questions"]:
        out.append("<p>Questions to customers today: " + ", ".join(
            f"{n} {v.replace('_', ' ')}" for v, n in sorted(d["questions"].items())) + ".</p>")
    out.append("</section>")

    les = d["lessons"]
    models = "; ".join(f"{html.escape(m or 'unknown')} with prompt {html.escape(p or '?')} ({n} cases)"
                       for m, p, n in d["models"]) or "no cases yet"
    out.append(f"<section><h2>The AI</h2><p>Deciding today (finished cases): {models}.</p><p>Lessons from managers: "
               f"{les.get('in_use', 0)} in use, {les.get('on_trial', 0)} on trial, {les.get('turned_down', 0)} "
               f"turned down. A lesson is used only after it beats the current prompt on secret test tickets.</p>"
               f"</section>")

    def where(route: str, status: str | None) -> tuple[str, bool]:
        if route == "paid" and status == "FAILED_TERMINAL":
            return "Refused by the vault or the bank after the rules passed; with a person", False
        if route == "paid" and status not in (None, "COMMITTED"):
            return "Paid automatically, not yet confirmed by the bank", True
        return dict((k, n) for k, n, _ in ROUTES)[route], True

    rows = "".join(f"<tr><td>{t:%H:%M}</td><td>{html.escape(disp)}</td><td>{where(r, st)[0]}</td>"
                   f"<td class=\"num\">{_money(a) if a and where(r, st)[1] else ''}</td>"
                   f"<td>{html.escape(_plain(why))}</td></tr>"
                   for t, disp, r, a, why, st in d["recent"])
    out.append("<section><h2>Latest decisions</h2>" + (
        f"<table><thead><tr><th>Time</th><th>Case</th><th>Where it went</th><th class=\"num\">Paid</th>"
        f"<th>Why</th></tr></thead><tbody>{rows}</tbody></table>" if rows else "<p>None yet.</p>") + "</section>")
    out.append("<footer>Ids, amounts and reason codes only: no ticket text or names are shown here. "
               "The same numbers are in the agent's OpenTelemetry traces (gen_ai.* attributes).</footer>"
               "</main></body></html>")
    return "".join(out)


def main() -> None:
    import argparse
    import os

    import psycopg
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="results/control_room.html")
    ap.add_argument("--dsn", default=os.environ.get("AEGIS_ADMIN_DSN", "postgresql://app:app@localhost:5432/agentdb"))
    ap.add_argument("--vault", default=os.environ.get("AEGIS_VAULT_URL", "http://localhost:9100"))
    args = ap.parse_args()
    with psycopg.connect(args.dsn) as conn:
        page = render(gather(conn, args.vault))
    with open(args.out, "w", encoding="utf-8") as fh:
        fh.write(page)
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
