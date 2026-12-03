# Home Cash launch roadmap

Checkpoint 030.6.27: Wi-Fi and cellular simulated withdrawals passed. Same Tailscale URL for both.

## Launch gates
- [ ] Held repayment integration tests
- [ ] Cash deposit repayments, bank/Venmo repayments, cash loans
- [ ] Corrections, reversals, retries and reconciliation
- [ ] Unified access with hardware enabled; remote non-drawer operations; enforce local-only hardware access through trusted proxy boundary, not Origin alone
- [ ] Recovery, concurrent access, power failure and USB disconnect tests
- [ ] Restrict production YNAB access and writes, protect token, enforce server authorization and review tailnet membership/MFA before live funds
- [ ] Automatic backups and restore test
- [ ] Actual opening balances, denomination count, final live tests

## Long-term backlog
- [ ] Tailnet Lock, granular access policies and ongoing MFA review
- [ ] SSH key authentication
- [ ] Stronger app authentication without unnecessary login prompts
- [ ] Database and backup encryption
- [ ] In-app updates and rollback
- [ ] Temperature-controlled fan
- [ ] Push notifications

Do not enable live funds until essential authorization, accounting and recovery gates pass.

- [ ] Offline wallet spending, receipts and child purchase drafts; durable local queue, unique IDs, server validation, conflict review and YNAB deduplication. Never allow offline drawer operations, held repayments or bank transfers. Keep offline safety lock for launch.
