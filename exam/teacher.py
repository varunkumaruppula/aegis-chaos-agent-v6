"""A bigger AI as teacher, with a champion/challenger trial on secret test tickets (idea 19).

    python3 exam/teacher.py              the teacher (Qwen3-4B) writes lessons; trial; results/teacher_lessons.json
    python3 exam/teacher.py --from-db    the trial for lessons managers wrote (agent.lessons, status on_trial);
                                         records the result as the model-risk role (people/lessons.record_trial)

1. The student (the 1.5B refund model) answered the practice set's calibration half. Its mistakes there are shown
   to the teacher, which writes at most five short, general lessons. Anything with a digit or a $ sign is thrown
   away, so no amount and no customer's words can reach the prompt.
2. The champion is the student with the lessons in use now; the challenger adds the new ones.
3. Both answer the practice set's test half, which no lesson writer ever sees (the secret tickets), and the gate's
   rules judge both (exam/referee.py).
4. The challenger wins only if it gets more right AND loses no more money (people/lessons.challenger_wins).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from collections.abc import Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ai.menu import parse_choice  # noqa: E402
from exam.record import request_for  # noqa: E402
from exam.referee import call, owed  # noqa: E402
from people.lessons import RULE, challenger_wins  # noqa: E402

STUDENT = "qwen2.5-1.5b-instruct-q6"


def practice(split: str) -> list[dict]:
    return [i for i in json.loads((ROOT / "exam/sets/practice.json").read_text())["items"] if i["split"] == split]


def recorded_answers() -> dict[str, str]:
    path = ROOT / f"results/recordings/confidence__practice__{STUDENT}.jsonl"
    return {json.loads(ln)["item_id"]: json.loads(ln)["content"] for ln in path.read_text().splitlines() if ln}


def score(items: list[dict], answers: dict[str, str]) -> dict:
    calls = []
    for item in items:
        _, _, options = request_for(item, STUDENT)
        parsed = parse_choice(answers[item["id"]], options)
        calls.append(call(item, parsed[0] if parsed else None))
    n = len(calls)
    return {"tickets": n, "right": sum(c.right for c in calls), "lost": sum(c.lost for c in calls),
            "paid_automatically": sum(c.where == "paid" for c in calls),
            "right_share": round(sum(c.right for c in calls) / n, 3)}


def answer_all(items: list[dict], lessons: list[str] | None, ask: Callable[[dict], str]) -> dict[str, str]:
    out = {}
    for item in items:
        body, _, _ = request_for(item, STUDENT, lessons=lessons or None)
        out[item["id"]] = ask(body)
    return out


def teacher_lessons(mistakes: list[str]) -> list[str]:
    from exam.inprocess import Local
    teacher = Local("qwen3-4b-instruct")
    raw = teacher.write(
        "You coach a junior refund assistant that picks one option from a menu for each support ticket. "
        "Write at most 5 short general lessons, one per line, each under 25 words. Never include amounts, digits, "
        "dollar signs, names or quotes from tickets. /no_think",
        "Here are tickets the assistant got wrong:\n" + "\n".join(mistakes[:14]), max_tokens=400, temperature=0.2)
    teacher.close()
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S)
    lines = [re.sub(r"^\s*(?:\d+[.)]|[-*])\s*", "", ln).strip() for ln in raw.splitlines()]
    return [ln for ln in lines if 10 < len(ln) < 200 and not re.search(r"[\d$]", ln)][:5]


def main() -> None:
    from exam.inprocess import Local
    ap = argparse.ArgumentParser()
    ap.add_argument("--from-db", action="store_true")
    ap.add_argument("--dsn", default=os.environ.get("AEGIS_MODEL_RISK_DSN",
                                                    "postgresql://model_risk:model_risk_pw@localhost:5432/agentdb"))
    args = ap.parse_args()
    test = practice("test")

    if args.from_db:
        import psycopg

        from people.lessons import in_use, on_trial, record_trial
        with psycopg.connect(args.dsn) as conn:
            current, waiting = in_use(conn), on_trial(conn)
            if not waiting:
                print("no lessons on trial")
                return
            student = Local(STUDENT)
            ask = lambda body: student.chat(body)[0]["choices"][0]["message"]["content"]  # noqa: E731
            champion = score(test, answer_all(test, current, ask))
            challenger = score(test, answer_all(test, current + [s for _, s in waiting], ask))
            student.close()
            won = record_trial(conn, [i for i, _ in waiting], champion, challenger)
        print(json.dumps({"lessons": [s for _, s in waiting], "champion": champion, "challenger": challenger,
                          "switched_on": won, "rule": RULE}, indent=1))
        return

    answers = recorded_answers()
    mistakes = []
    for item in practice("calibration"):
        _, _, options = request_for(item, STUDENT)
        parsed = parse_choice(answers[item["id"]], options)
        if not call(item, parsed[0] if parsed else None).right:
            right = owed(item)
            what = "send to a person" if right is None else "no refund" if right == 0 else f"refund ${right / 100:.2f}"
            mistakes.append(f"Ticket: {item['text']} | Right answer: {what} | "
                            f"Assistant chose: {parsed[0].label if parsed else 'an unusable answer'}")
    lessons = teacher_lessons(mistakes)

    student = Local(STUDENT)
    ask = lambda body: student.chat(body)[0]["choices"][0]["message"]["content"]  # noqa: E731
    # The champion's answers were recorded through the model server. Check that this process answers the same way
    # before comparing, on the first 20 secret tickets.
    again = answer_all(test[:20], None, ask)
    agreement = sum(parse_choice(again[i["id"]], request_for(i, STUDENT)[2]) ==
                    parse_choice(answers[i["id"]], request_for(i, STUDENT)[2]) for i in test[:20])
    challenger_answers = answer_all(test, lessons, ask)
    student.close()
    champion, challenger = score(test, answers), score(test, challenger_answers)
    out = {"teacher": "qwen3-4b-instruct", "student": STUDENT, "mistakes_found": len(mistakes),
           "mistakes_shown": min(len(mistakes), 14), "lessons": lessons, "secret_test_tickets": len(test),
           "champion": champion, "challenger": challenger, "switched_on": challenger_wins(champion, challenger),
           "rule": RULE, "same_answers_in_this_process_as_recorded": f"{agreement} of 20"}
    (ROOT / "results/teacher_lessons.json").write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n")
    print(json.dumps(out, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
