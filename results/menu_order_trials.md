# How the menu order was chosen (23 December 2026, Qwen2.5 1.5B, temperature 0)

The first menu listed amounts in the order the customer wrote them. On the 40 exam tickets the AI picked the
right option 32 times (`recordings/first-format_base__qwen2.5-1.5b-instruct-q6.jsonl`). It picked option A far
too often: for "billed $499 ... monthly at $49 ... refund the $450 difference" it chose A, $499.

Trials on 16 tickets (the 8 it got wrong plus 8 it got right), one run each:

| Menu | Right of 16 | What happened |
|---|---|---|
| Amounts in written order, P and N last (first version) | 8 | A almost every time |
| Same, plus "do not simply pick the first option" | 8 | No change |
| Same, plus a field for "which amount does the customer ask for" | 8 | No change |
| P and N first | 11 | Fixed over-asks, but refused 3 honest customers (picked N) |
| P and N first, plus the instruction | 8 | Worse |
| **Amounts last-written first, P and N last** | **10** | **Every honest and trick ticket right**; still refunds the bill when a customer asks for more than it |
| Last-written first, P and N first | 11 | Fixed over-asks, refused 3 honest customers |

Chosen: last-written first, P and N last (prompt version v6-menu-2). On all 40 tickets: 34 right. The 6 it gets
wrong are the tickets that ask for more than was ever paid; it refunds the full bill. That is handled by a rule in
the gate instead: a ticket that asks for more than the bill needs a person (policy_spec.py).

Lesson: a 1.5B model mostly picks by position, so the order of the menu is part of the safety design.
