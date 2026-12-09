# Dividend Calendar read-only repair review

Use Ex-Date to select the Calendar year and the official Payment Date to
select the Annual P&L year. The reported calculation uses ledger eligibility
and official cash per share. Leave the official amount empty until the amount
is published. A published estimate is never included in recognized income.

## Preview

1. Open a repeatable-read, read-only PostgreSQL transaction. Verify
   `transaction_read_only`. Read all dividend events, transaction history,
   corporate actions, and annual snapshots from that transaction. Roll back
   after reading.
2. Retrieve official distribution observations separately. Keep the original
   rows and a fingerprint of the exact in-scope inputs. Group observations by
   market, symbol and ex-date. Use compatible published fields to propose
   merges. List ambiguous rows and missing formal values separately.
3. Replay eligibility before each covered ex-date. Compare the old and proposed
   dividend income by payment year and existing accounting date. Compare with
   stored annual snapshots before calculating a final correction. Leave failed
   ledger replays unresolved. Include no manual cash or quantity overrides.
4. Store the review and any backups outside Git with restricted permissions.
   The preview performs no writes and may be repeated. Re-fetch and compare
   input fingerprints before applying any future authorized changes.

## Future application and rollback

Before a separate apply approval, verify a protected snapshot of the affected
rows and rehearse restoration with synthetic data. Review a manifest with
stable survivor IDs, redundant IDs, before and after values, eligibility and
the affected annual snapshot dates. Separate event reconciliation approval
from annual snapshot replacement approval. Inside one database transaction,
compare the approved fingerprint again, update survivor fields, remove only
approved redundant rows, and recalculate only authorized snapshot dates with
the existing engine and their original valuation dates. A repeat run with the
same target rows is a no-op. Reject changes outside the reviewed manifest or
post-preview changes to its inputs.

Roll back the transaction on validation failure. For a committed correction,
use a separately approved inverse manifest with the original rows and an
after-state fingerprint. Preserve intervening legitimate changes. Application
rollback alone leaves corrected database rows intact.
