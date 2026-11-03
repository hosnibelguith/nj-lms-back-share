# Sandbox payment accounting

Funded loan API balances and payoff quotes now use dated actual receipts and charges: remaining cash capital + financed brokerage + earned unpaid interest + unpaid additional fees, less unapplied credit. Future scheduled interest is excluded. `scheduled_balance` retains the separate contractual schedule total. Missing historical evidence produces a null current balance and a reconciliation warning, never a guessed amount.

Payments snapshot their allocation order on completion. Changing lending settings affects subsequent receipts on existing and new loans. Receipt allocations and reversals are persisted in `LoanAccountEntry`; explicit corrections retain revisions or voided entries. Known timestamps determine same-day posting order, avoiding UUID-dependent allocation changes. Financed brokerage remains separate from cash capital in accounting and combines with it in the Principal table column.

`LoanCharge` stores non-interest-bearing NSF and administrative charges independently of collection installments. Each source key is unique per loan, so recovery schedules and repeated callbacks do not duplicate charges. Returned settlements restore their original allocation buckets; failed attempts never pay down the balance.

`GET /api/loans/{id}/account-history/` is lender-scoped and read-only. It supplies actual payment history, component balances, charges, returns, failures and processor identity. The frontend shows this history separately from the future schedule, with no transaction-fee column. Manual receipt edit/revert actions remain available.

Funding, collection and webhook records include processor identity. Transaction IDs are unique per processor. Existing transactions are identified as Zūm Rails; Zūm webhook correlation and settlement polling exclude other providers. Connecting a second provider is a separate integration.

Loan summary cards now count filtered loans, including EFT/Interac modes. In Collections no longer counts failed attempts. Pagination discards responses from a previous filter selection.

## Deployment and reconciliation

Deploy the backend before the frontend. The existing Heroku release command runs migrations:

- 0026 freezes the current allocation policy for existing receipts. Earlier policy history did not exist and cannot be reconstructed.
- 0027 adds charge/accounting records and processor identity/constraints.
- 0028 backfills evidenced historical charges and receipt/reversal allocations without changing stored schedule totals or sending processor requests.

Audit each configured database after migration with `python manage.py reconcile_loan_accounts --database <alias>`. `--apply` optionally backfills evidenced entries; neither mode invents missing dates or pricing. Loans reported as requiring review need their historical source data corrected before a reliable current payoff can be quoted.

## Validation

Targeted backend regression coverage includes full/partial payments, both allocation policies, same-day ordering, reversals, staff corrections, historical migrations, provider isolation, tenant isolation, filters and collections recovery. Frontend table rendering is checked by `node scripts/test-loan-account-history.cjs`; the production webpack build also passes. Live browser verification is unavailable in this session. The repository has pre-existing TypeScript errors and legacy processor/collections test failures reproduced on the unchanged baseline.
