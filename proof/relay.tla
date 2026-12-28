------------------------------ MODULE relay ------------------------------
(* The outbox relay and the bank, as a state machine (idea 14). TLC checks every reachable state for small
   sizes: two workers, one refund, up to MaxFence claims, and a network that may lose, duplicate and reorder
   messages, while workers stall and leases expire at any moment. The two switches plant the bugs that the
   fence tokens and the idempotency key exist to prevent; with them on, TLC must find a counterexample. *)
EXTENDS Naturals, FiniteSets

CONSTANTS Workers, MaxFence, UnfencedUpdates, BankIgnoresKey

VARIABLES status, fence, wstate, wfence, net, bankMax, payments, everCommitted

vars == <<status, fence, wstate, wfence, net, bankMax, payments, everCommitted>>

Msg == [kind: {"post", "ok", "rej"}, w: Workers, f: 0..MaxFence]

Init ==
  /\ status = "PENDING" /\ fence = 0
  /\ wstate = [w \in Workers |-> "idle"] /\ wfence = [w \in Workers |-> 0]
  /\ net = {} /\ bankMax = 0 /\ payments = 0 /\ everCommitted = FALSE

\* A worker claims the row: a new fence token. A row in flight can be taken over once its lease has expired,
\* which may happen at any moment (a stalled worker).
Claim(w) ==
  /\ status \in {"PENDING", "INFLIGHT"} /\ wstate[w] = "idle" /\ fence < MaxFence
  /\ fence' = fence + 1 /\ wfence' = [wfence EXCEPT ![w] = fence + 1]
  /\ status' = "INFLIGHT" /\ wstate' = [wstate EXCEPT ![w] = "sent"]
  /\ net' = net \cup {[kind |-> "post", w |-> w, f |-> fence + 1]}
  /\ UNCHANGED <<bankMax, payments, everCommitted>>

\* The bank: refuses a fence older than one it has seen; pays at most once per idempotency key.
BankReceive(m) ==
  /\ m \in net /\ m.kind = "post"
  /\ IF m.f < bankMax
       THEN /\ net' = (net \ {m}) \cup {[kind |-> "rej", w |-> m.w, f |-> m.f]}
            /\ UNCHANGED <<bankMax, payments>>
       ELSE /\ bankMax' = m.f
            /\ payments' = IF payments = 0 \/ BankIgnoresKey THEN payments + 1 ELSE payments
            /\ net' = (net \ {m}) \cup {[kind |-> "ok", w |-> m.w, f |-> m.f]}
  /\ UNCHANGED <<status, fence, wstate, wfence, everCommitted>>

Lose(m) == /\ m \in net /\ net' = net \ {m} /\ UNCHANGED <<status, fence, wstate, wfence, bankMax, payments, everCommitted>>
Duplicate(m) == /\ m \in net /\ m.kind = "post" /\ wstate[m.w] = "sent" /\ UNCHANGED vars  \* a copy stays in flight

GetAnswer(w) ==
  \E m \in net : /\ m.w = w /\ m.f = wfence[w] /\ m.kind \in {"ok", "rej"} /\ wstate[w] = "sent"
                 /\ wstate' = [wstate EXCEPT ![w] = IF m.kind = "ok" THEN "paid" ELSE "rejected"]
                 /\ net' = net \ {m}
                 /\ UNCHANGED <<status, fence, wfence, bankMax, payments, everCommitted>>

TimeOut(w) == /\ wstate[w] = "sent" /\ wstate' = [wstate EXCEPT ![w] = "no_answer"]
              /\ UNCHANGED <<status, fence, wfence, net, bankMax, payments, everCommitted>>

\* Writing the outcome: only with the current fence token (unless the bug switch is on).
Mine(w) == UnfencedUpdates \/ fence = wfence[w]

Commit(w) ==
  /\ wstate[w] = "paid" /\ wstate' = [wstate EXCEPT ![w] = "idle"]
  /\ IF Mine(w) THEN /\ status' = "COMMITTED" /\ fence' = fence + 1 /\ everCommitted' = TRUE
                ELSE UNCHANGED <<status, fence, everCommitted>>
  /\ UNCHANGED <<wfence, net, bankMax, payments>>

Park(w) ==   \* out of attempts without an answer: wait for a person (the bank may have paid)
  /\ wstate[w] = "no_answer" /\ wstate' = [wstate EXCEPT ![w] = "idle"]
  /\ IF Mine(w) THEN /\ status' = "PARKED" /\ fence' = fence + 1 ELSE UNCHANGED <<status, fence>>
  /\ UNCHANGED <<wfence, net, bankMax, payments, everCommitted>>

Drop(w) == /\ wstate[w] = "rejected" /\ wstate' = [wstate EXCEPT ![w] = "idle"]
           /\ UNCHANGED <<status, fence, wfence, net, bankMax, payments, everCommitted>>

\* The event feed or the nightly reconciliation settles a parked row from what the bank knows.
Settle ==
  /\ status = "PARKED" /\ payments > 0
  /\ status' = "COMMITTED" /\ fence' = fence + 1 /\ everCommitted' = TRUE
  /\ UNCHANGED <<wstate, wfence, net, bankMax, payments>>

Next == \/ \E w \in Workers : Claim(w) \/ GetAnswer(w) \/ TimeOut(w) \/ Commit(w) \/ Park(w) \/ Drop(w)
        \/ \E m \in net : BankReceive(m) \/ Lose(m) \/ Duplicate(m)
        \/ Settle

Spec == Init /\ [][Next]_vars

TypeOK == status \in {"PENDING", "INFLIGHT", "COMMITTED", "PARKED"} /\ net \subseteq Msg /\ payments \in 0..3

AtMostOnePayment == payments <= 1                          \* the customer is never paid twice
CommittedMeansPaid == status = "COMMITTED" => payments > 0  \* never "done" without the money moving
CommittedStaysCommitted == everCommitted => status = "COMMITTED"  \* a late, stale worker cannot undo it
=============================================================================
