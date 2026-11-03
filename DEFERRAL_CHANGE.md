Deferral changes are implemented locally in `sandbox-lms-back` and `sandbox-lms-front`.

- The selected installment moves one payment period beyond the last installment, including when it was already last. Existing business-day adjustments still apply.
- Other installments retain their dates and amounts. The deferred installment retains its full amount plus the existing calculation of one period's additional interest (14 days for biweekly loans).
- A separate $35 fee is scheduled on the original date. It does not enter loan totals, principal, payoff calculations, installment allocations, or repayment counts.
- Manual and processor fee receipts do not reduce the loan balance or trim the schedule. Returned fee receipts remain separate unpaid fees and do not become loan-payment recovery rows.
- The API supplies `can_defer`; the UI hides Defer for ineligible payments. The backend rejects pending/processing/completed payments and processing/completed collection attempts, including stale scheduled payment rows.
- Fee receipts cannot be edited or reverted through ordinary loan-repayment actions. The dialog explains the extra interest and separate fee.

Validation:

- 15 new deferral tests pass, covering movement, balances, interest, receipt allocation, collection eligibility, settlement/return, schedule healing, and legacy migration.
- 130 backend tests run: 129 pass. `loans.tests_capital_allocation.OpenInstallmentShapeTests.test_completed_nsf_sequences_keep_one_fee_per_failure_and_a_regular_tail` fails identically in an isolated checkout of unchanged HEAD; it is unrelated to these edits.
- 21 frontend tests and the payment-history render checks pass.
- TypeScript reports 43 existing diagnostics, identical to unchanged HEAD. No new diagnostics.
- Migration consistency and diff whitespace checks pass.
- The shared daily-interest engine and base calculator formula implementations were not changed.

Deployment:

- No deployment or customer database migration was performed. Tests used an isolated in-memory database.
- Apply backend migration `0030_separate_deferral_fees` with this backend release before exposing the updated frontend. It removes legacy fees from loan totals and only unpaid fees from the balance, retaining fee records and writing a per-loan audit entry.
- The data migration stops if an existing loan's totals cannot support that reconciliation; review that loan instead of silently changing an inconsistent balance. The migration intentionally has no automatic reverse operation.
- A live browser test remains outstanding because browser control was unavailable in this session.

Backend regression command:

```sh
.venv/bin/python manage.py test loans.tests_deferral loans.tests_payment_schedule loans.tests_daily_interest loans.tests_interest_breakdown loans.tests_capital_allocation loans.tests_allocation_snapshot loans.tests_account_history loans.tests_funded_reschedule loans.tests_permanent_schedule loans.tests.ScheduleFrequencyAndDeferralInterestTests loans.tests_early_renewal loans.tests_renewal_settings --settings=config.settings_payment_processor_test --noinput
```
