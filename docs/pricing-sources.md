# Where the price-of-a-no defaults come from (money/pricing.py)

| Input | Default | Source |
|---|---|---|
| Dispute fee | $15 | Stripe, US: charged when a dispute is received, whether the merchant wins or loses ([Stripe support, June 2025 pricing updates for disputes](https://support.stripe.com/questions/june-2025-pricing-updates-for-disputes)) |
| Counter fee | $15 | Stripe, US: charged when the merchant counters a dispute initiated after 17 June 2025, returned if the merchant wins (same page) |
| Staff time per dispute | $25 | Illustration only. Use your own cost per dispute handled. |
| Staff time per person-queue review | $4 | Illustration only. Use your own: minutes per review x loaded hourly cost. |
| Share of refused customers who dispute | 15% | Illustration only. Measure it: refused tickets followed by a dispute on the same charge. |
| Share of disputes the merchant wins | 30% | Illustration only. Your processor's dashboard shows your own win rate. |
| Share of refused customers who leave, and their future value | 20%, $60 | Illustration only. From your retention data. |

Other processors charge different fees; card networks also charge merchants in some dispute programmes. The
formula and its worked example are in `money/pricing.py` and `tests/test_v6_money.py` (test 41).

## Running the models (results/model_cost.json)

| Price | Value | Source |
|---|---|---|
| A 2-vCPU, 8 GiB machine like the one the models were timed on (a 3rd-generation Xeon, Ice Lake: AVX-512 and VNNI, no AMX) | $0.096 an hour | AWS m6i.large, on demand, us-east-1, as listed in December 2026 by [doit.com](https://www.doit.com/compute/spot/us-east-1/m6i.large) and [holori.com](https://calculator.holori.com/aws/ec2/m6i.large) |

The first experiments ran on a machine with Intel AMX (the kind of an m7i.large, $0.1008 an hour on the same
pages); the machine was replaced mid-way by one without it. So every model in the cost chart is timed again on the
same machine, the one priced above (`exam/model_race.py` records which machine in its results).
