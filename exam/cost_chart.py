"""The cost chart (idea 9): dollars per 1,000 tickets for each model in the race, with what each got wrong.

    python3 exam/cost_chart.py      results/model_cost.json -> results/model_cost.svg

One measure, so one bar per model on one axis; the money lost is a different measure and is written beside each
bar, not drawn on a second axis. Static SVG (it is shown in the README), light background.
"""
from __future__ import annotations

import html
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAMES = {"qwen2.5-0.5b-instruct-q8": "Qwen2.5 0.5B", "qwen2.5-1.5b-instruct-q6": "Qwen2.5 1.5B",
         "qwen3-4b-instruct": "Qwen3 4B", "phi-3-mini-4k-instruct-q4": "Phi-3-mini 3.8B",
         "smollm2-1.7b-instruct-q4": "SmolLM2 1.7B"}


def svg(rows: list[dict], price: str) -> str:
    width, left, right, row_h, top = 760, 230, 90, 46, 84
    plot = width - left - right
    top_value = max(r["dollars_per_1000_tickets"] for r in rows)
    step = 0.1 if top_value <= 0.6 else 0.2 if top_value <= 1.2 else 0.5
    ticks = [round(i * step, 2) for i in range(int(top_value / step) + 2)]
    scale = plot / ticks[-1]
    height = top + row_h * len(rows) + 56
    out = [(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}" '
            'font-family="-apple-system,Segoe UI,Roboto,Helvetica Neue,Arial,sans-serif" role="img" '
            'aria-label="Dollars per 1,000 tickets for each model">'),
           f'<rect width="{width}" height="{height}" fill="#ffffff"/>',
           ('<text x="0" y="22" font-size="17" font-weight="650" fill="#191919">What 1,000 tickets cost to decide, '
            'one at a time on two CPU cores</text>'),
           f'<text x="0" y="44" font-size="13" fill="#666666">{html.escape(price)}.</text>',
           ('<text x="0" y="62" font-size="13" fill="#666666">Each model timed on the same 40 base tickets. Beside '
            'each: how many of 90 secret practice tickets it paid wrongly.</text>')]
    for t in ticks:
        x = left + t * scale
        out.append(f'<line x1="{x:.1f}" y1="{top - 6}" x2="{x:.1f}" y2="{top + row_h * len(rows)}" stroke="#e7e7e7"/>')
        out.append(f'<text x="{x:.1f}" y="{top + row_h * len(rows) + 18}" font-size="12" fill="#666666" '
                   f'text-anchor="middle">${t:.2f}</text>')
    for i, r in enumerate(sorted(rows, key=lambda r: r["dollars_per_1000_tickets"])):
        y = top + i * row_h
        w = max(2.0, r["dollars_per_1000_tickets"] * scale)
        name = html.escape(NAMES.get(r["model"], r["model"]))
        lost = r["practice_lost"]
        out.append(f'<text x="0" y="{y + 18}" font-size="14" font-weight="600" fill="#191919">{name}</text>')
        out.append(f'<text x="0" y="{y + 35}" font-size="12" fill="#666666">{r["seconds_per_ticket"]:.1f} s a '
                   f'ticket; paid wrongly: {lost} of 90</text>')
        # the bar starts square at the baseline and ends rounded (4px) at its value
        out.append(f'<path d="M{left},{y + 8} h{w - 4:.1f} a4,4 0 0 1 4,4 v12 a4,4 0 0 1 -4,4 h-{w - 4:.1f} z" '
                   f'fill="#257de0"><title>{name}: ${r["dollars_per_1000_tickets"]:.3f} per 1,000 tickets</title></path>')
        out.append(f'<text x="{left + w + 8:.1f}" y="{y + 25}" font-size="13" fill="#191919">'
                   f'${r["dollars_per_1000_tickets"]:.2f}</text>')
    out.append(f'<line x1="{left}" y1="{top - 6}" x2="{left}" y2="{top + row_h * len(rows)}" stroke="#c2c2c2"/>')
    out.append(f'<text x="0" y="{height - 8}" font-size="11" fill="#666666">Source: results/model_race.json and '
               f'results/model_cost.json. A GPU or batching tickets would cost far less per ticket.</text></svg>')
    return "\n".join(out)


def main() -> None:
    src = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "results/model_cost.json"
    data = json.loads(src.read_text())
    (ROOT / "results/model_cost.svg").write_text(svg(data["models"], data["price"]) + "\n")
    print("wrote results/model_cost.svg")


if __name__ == "__main__":
    main()
