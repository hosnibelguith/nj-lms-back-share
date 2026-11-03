Collection status update

A single rejected/failed installment enters In Collections. A successful EFT repayment restores EFT Active. A successful one-time Interac repayment displays Interac Active while keeping the EFT collection agreement and future EFT processing enabled. The next successful EFT repayment displays EFT Active again.

The active label is tracked separately from `collection_mode`. An explicit Interac Arrangement still disables EFT. Full repayment remains Paid Off; an ordinary receipt does not restart a stopped loan. Fee-only receipts and backdated receipts predating the failure do not recover the loan. The three-failure auto-stop policy and the calculator are unchanged.

Loan filters and status-summary counts use the same active-label rule. Reverting the tracked receipt restores the earlier qualifying label, or returns a recovered loan to In Collections under the existing reversal rule.

Migration 0031 adds the optional active-status receipt link and backfills existing active loans with an evidenced completed Interac recovery. It does not alter balances or collection modes.

Validation: 159 backend tests passed (including 15 new status tests), 21 frontend tests passed, payment-history render checks passed, and migration consistency checks passed. Backend suites include collection/recovery, deferral, account history, payment schedule, daily interest, funded rescheduling, and renewal tests. Live release and HTTP health checks are performed after deployment; no customer payments are submitted as deployment checks.
