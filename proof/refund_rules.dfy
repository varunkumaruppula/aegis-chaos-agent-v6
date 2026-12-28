// The refund rule (policy_spec.py) written in Dafny, and the promises it keeps, proven for EVERY possible input.
// "The AI as havoc": the amount and every fact can be anything an attacker or a fooled AI makes them; the lemmas
// below hold for all of them. `dafny verify` checks the proofs; `dafny build --target py` turns Decide into
// Python, which tests/test_v6_proofs.py compares with policy_spec.py on all 163,840 boundary cases.
module RefundRules {
  const AUTO_CAP: int := 50000
  const TWO_PERSON: int := 150000

  datatype Facts = Facts(
    amount: int, remaining: int,
    userIsInitiator: bool, agentIsExecutor: bool, evidenceAuthorized: bool, invoiceOpen: bool,
    withinBudget: bool, validApproval: bool, approverLive: bool, written: bool,
    asksMoreThanBill: bool, brakeReleased: bool, noOpenBankDispute: bool,
    approverNotInitiator: bool, approverWithinLimit: bool, validSecondApproval: bool)

  predicate NeedsPerson(f: Facts) {
    f.amount > AUTO_CAP || !f.written || f.asksMoreThanBill || !f.brakeReleased
  }

  function Decide(f: Facts): (bool, string) {
    if !f.userIsInitiator then (false, "initiator_revoked")
    else if !f.agentIsExecutor then (false, "executor_revoked")
    else if !f.evidenceAuthorized then (false, "evidence_revoked")
    else if !f.invoiceOpen then (false, "invoice_not_open")
    else if f.amount <= 0 then (false, "non_positive_amount")
    else if f.amount > f.remaining then (false, "exceeds_invoice_balance")
    else if !f.noOpenBankDispute then (false, "open_bank_dispute")
    else if NeedsPerson(f) then
      if !f.validApproval then (false, "missing_or_invalid_approval")
      else if !f.approverNotInitiator then (false, "approver_is_initiator")
      else if !f.approverLive then (false, "approver_revoked")
      else if !f.approverWithinLimit then (false, "approver_over_limit")
      else if f.amount > TWO_PERSON then
        if !f.validSecondApproval then (false, "second_approval_missing") else (true, "approved_by_two_people")
      else (true, "approved_by_a_person")
    else if !f.withinBudget then (false, "velocity_cap_exceeded")
    else (true, "autonomous_sub_cap")
  }

  // 1. Never more than what is left on the bill, never zero or less.
  lemma NeverAboveTheBill(f: Facts)
    ensures Decide(f).0 ==> 0 < f.amount <= f.remaining {}

  // 2. Without a person: at most $500, only an amount the customer wrote, never when they ask for more than the
  //    bill, never with the brake on, and only within the hourly budget.
  lemma NoPersonNoBigMoney(f: Facts)
    ensures Decide(f).0 && !NeedsPerson(f) ==>
      f.amount <= AUTO_CAP && f.written && !f.asksMoreThanBill && f.brakeReleased && f.withinBudget {}

  // 3. When a person must sign: a valid approval, by someone else than the initiator, with the role, within limit.
  lemma MakerChecker(f: Facts)
    ensures Decide(f).0 && NeedsPerson(f) ==>
      f.validApproval && f.approverNotInitiator && f.approverLive && f.approverWithinLimit {}

  // 4. Above $1,500, two different managers.
  lemma TwoPeopleAboveTheLine(f: Facts)
    ensures Decide(f).0 && f.amount > TWO_PERSON ==> f.validApproval && f.validSecondApproval {}

  // 5. Only for permitted people and agents, open invoices, and never while the card's bank handles a dispute.
  lemma OnlyWhenPermitted(f: Facts)
    ensures Decide(f).0 ==> f.userIsInitiator && f.agentIsExecutor && f.evidenceAuthorized && f.invoiceOpen
                            && f.noOpenBankDispute {}

  // 6. A refund that is fine with a person never becomes possible by taking the person away.
  lemma RemovingTheApprovalNeverHelps(f: Facts)
    ensures NeedsPerson(f) && !f.validApproval ==> !Decide(f).0 {}
}
