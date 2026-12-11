# 0003: Hard accuracy findings hold the record back; the pipeline never "fixes" source data

## Status
Accepted

## Context
The accuracy rules (`rules.py`) find records that would be inaccurate if furnished. Examples are a charged-off account with no DOFD, a DOFD that moved later while the account stayed delinquent, a paid account with a balance, and an open dispute not marked XB. The pipeline could patch these on the way out, for instance by carrying the previous DOFD forward or zeroing the balance. Two problems:

1. **The bureau and the servicer would disagree.** A consumer calling the servicer would hear one balance and see another on their report.
2. **The pipeline would be guessing.** Is the DOFD wrong, or was the previous one wrong? Only servicing can say.

## Decision
- **Hard rules** (`chargeoff_no_dofd`, `dofd_reaged`, `paid_with_balance`, `dispute_not_flagged`) remove the record from that month's submission and route it to servicing operations with the rule that fired.
- **Soft rules** (`closed_no_date`, `current_with_past_due`, `forbearance_aged`, `dispute_overdue`) are furnished and queued for review. They are either less harmful to the consumer, or they concern the servicer's own process (an overdue investigation), not the record's content.
- The pipeline never edits a value.

## Consequences
- Holding back is not free. An account that is not reported looks, to the bureau, like an account with no update. A defect that ops never fixes is withheld every month: in the bench, 40 charged-off accounts without a DOFD were held for months in a row. The hold queue therefore needs an owner and an age SLA, not just a dashboard.
- Rule precision has to stay near 1.0, or the gate withholds accurate records. In the bench, every rule had precision 1.0 against the servicer's defect ledger. That is expected because the rules are deterministic checks of deterministic obligations. Recall was 1.0 for every rule except re-aging, where 854 of 857 were caught.
