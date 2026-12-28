// The vault's hard limits (vault_service/app.py), proven: whatever sequence of requests arrives (the agent's app,
// its AI and its database fully in an attacker's hands, sending any amounts at any times), the refunds paid
// without a person never exceed $1,500 in ANY hour and $6,000 in ANY day, and never $500 in one refund.
// Time is in seconds and never goes backwards (the vault reads one database clock).
module VaultLimits {
  const CAP: int := 50000
  const HOUR: int := 3600
  const DAY: int := 86400
  const HOUR_LIMIT: int := 150000
  const DAY_LIMIT: int := 600000

  datatype Slip = Slip(time: int, amount: int)

  // Money in slips issued in the window (lo, hi].
  function Sum(s: seq<Slip>, lo: int, hi: int): int
    decreases |s|
  {
    if |s| == 0 then 0
    else Sum(s[..|s|-1], lo, hi) + (if lo < s[|s|-1].time <= hi then s[|s|-1].amount else 0)
  }

  predicate Sorted(s: seq<Slip>) { forall i, j :: 0 <= i < j < |s| ==> s[i].time <= s[j].time }
  predicate Positive(s: seq<Slip>) { forall i :: 0 <= i < |s| ==> 0 < s[i].amount <= CAP }

  // Every window that ends at a slip's time is within the limit.
  predicate SafeAtSlips(s: seq<Slip>, w: int, limit: int) {
    forall i :: 0 <= i < |s| ==> Sum(s, s[i].time - w, s[i].time) <= limit
  }

  predicate Good(s: seq<Slip>) {
    Sorted(s) && Positive(s) && SafeAtSlips(s, HOUR, HOUR_LIMIT) && SafeAtSlips(s, DAY, DAY_LIMIT)
  }

  lemma SumAppend(s: seq<Slip>, x: Slip, lo: int, hi: int)
    ensures Sum(s + [x], lo, hi) == Sum(s, lo, hi) + (if lo < x.time <= hi then x.amount else 0)
  {
    assert (s + [x])[..|s + [x]| - 1] == s;
  }

  lemma SumNonNegative(s: seq<Slip>, lo: int, hi: int)
    requires Positive(s)
    ensures Sum(s, lo, hi) >= 0
    decreases |s|
  {
    if |s| > 0 { SumNonNegative(s[..|s|-1], lo, hi); }
  }

  // A smaller window never holds more money.
  lemma SumMonotone(s: seq<Slip>, lo: int, hi: int, lo2: int, hi2: int)
    requires Positive(s) && lo2 <= lo && hi <= hi2
    ensures Sum(s, lo, hi) <= Sum(s, lo2, hi2)
    decreases |s|
  {
    if |s| > 0 { SumMonotone(s[..|s|-1], lo, hi, lo2, hi2); }
  }

  // Slips after hi do not count; with no slip in (h, hi], the window (lo, hi] holds what (lo, h] holds.
  lemma SumIgnoresEmptyTail(s: seq<Slip>, lo: int, h: int, hi: int)
    requires h <= hi && forall i :: 0 <= i < |s| ==> !(h < s[i].time <= hi)
    ensures Sum(s, lo, hi) == Sum(s, lo, h)
    decreases |s|
  {
    if |s| > 0 { SumIgnoresEmptyTail(s[..|s|-1], lo, h, hi); }
  }

  // The vault's check, exactly: issue only if this refund fits under both limits counted back from now.
  method Issue(s: seq<Slip>, now: int, amount: int) returns (s2: seq<Slip>, issued: bool)
    requires Good(s) && (|s| == 0 || s[|s|-1].time <= now)
    ensures Good(s2) && (issued ==> s2 == s + [Slip(now, amount)]) && (!issued ==> s2 == s)
  {
    if 0 < amount <= CAP && Sum(s, now - HOUR, now) + amount <= HOUR_LIMIT
       && Sum(s, now - DAY, now) + amount <= DAY_LIMIT {
      s2 := s + [Slip(now, amount)];
      issued := true;
      forall i | 0 <= i < |s2| ensures Sum(s2, s2[i].time - HOUR, s2[i].time) <= HOUR_LIMIT
                                && Sum(s2, s2[i].time - DAY, s2[i].time) <= DAY_LIMIT {
        SumAppend(s, Slip(now, amount), s2[i].time - HOUR, s2[i].time);
        SumAppend(s, Slip(now, amount), s2[i].time - DAY, s2[i].time);
      }
    } else {
      s2 := s;
      issued := false;
    }
  }

  // The headline promise: for ANY moment t (not only at slips), the hour and the day before it are within limits.
  lemma AnyWindowIsSafe(s: seq<Slip>, t: int)
    requires Good(s)
    ensures Sum(s, t - HOUR, t) <= HOUR_LIMIT && Sum(s, t - DAY, t) <= DAY_LIMIT
  {
    var k := -1;
    var i := 0;
    while i < |s|
      invariant 0 <= i <= |s| && -1 <= k < i
      invariant k >= 0 ==> s[k].time <= t
      invariant forall j :: k < j < i ==> s[j].time > t
    {
      if s[i].time <= t { k := i; }
      i := i + 1;
    }
    if k == -1 {
      SumIgnoresEmptyTail(s, t - HOUR, t - HOUR, t);
      SumIgnoresEmptyTail(s, t - DAY, t - DAY, t);
      SumZeroWhenEmpty(s, t - HOUR);
      SumZeroWhenEmpty(s, t - DAY);
    } else {
      // No slip lies in (s[k].time, t]: the later ones are after t, the earlier ones are not after s[k].time.
      forall j | 0 <= j < |s| ensures !(s[k].time < s[j].time <= t) {
        if j > k { } else if j < k { assert s[j].time <= s[k].time; }
      }
      SumIgnoresEmptyTail(s, t - HOUR, s[k].time, t);
      SumIgnoresEmptyTail(s, t - DAY, s[k].time, t);
      SumMonotone(s, t - HOUR, s[k].time, s[k].time - HOUR, s[k].time);
      SumMonotone(s, t - DAY, s[k].time, s[k].time - DAY, s[k].time);
    }
  }

  lemma SumZeroWhenEmpty(s: seq<Slip>, x: int)
    ensures Sum(s, x, x) == 0
    decreases |s|
  {
    if |s| > 0 { SumZeroWhenEmpty(s[..|s|-1], x); }
  }
}
