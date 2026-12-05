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

## Children's earned income and custodial Roth IRA logbook
- [ ] Both children: a single deposit question: “Was this money earned by working?” Yes opens earned-income details; No continues normal deposit without further classification, separate earned-income entries for payments outside drawer, work and payment dates, payer/contact, work description, hours/rate, gross compensation, payment method, evidence references and notes.
- [ ] Separate child investment allocation and parent match from eligible compensation; track actual contributions separately from planned allocations, tax year, quarterly totals, external IRA contributions, confirmation references and annual compensation/IRA limit checks. Do not automatically treat allowance, gifts or parent match as eligible compensation.
- [ ] Design cash custody and YNAB accounting for reserved investment money before enabling transfers; link deposit and income record atomically by transaction ID, preserve pending recovery, prevent duplicates, append corrections and export annual CSV records. No automatic brokerage transfer. Include tax eligibility review and backup/restore tests.

### Parent Roth Top-Up (confirmed preference)
- Default annual goal is the lesser of verified eligible IRA compensation and applicable annual IRA limit, accounting for other traditional/Roth IRA contributions. Parent top-up fills the remaining goal after child's own planned contributions and other contributions; not a dollar-for-dollar match. Example: $200 eligible compensation, $50 child allocation, $150 parent top-up. Track actual versus planned separately, tax year and quarterly funding, remaining unfunded room, and avoid counting prior parent contributions twice. Allow parent override without increasing eligible compensation. Flag gross receipts versus eligible net compensation for self-employment; no automatic assumption that all work payments qualify.

### Tax compliance safeguards (required before Roth logbook launch)
- Classify actual work arrangement: parent household, other household employer, parent sole proprietorship/parent-only partnership, corporation/other employer, independent self-employment, uncertain. Capture age at work/payment, payer identity, gross wages, expenses, withholding and net pay; track outside income and payer-specific annual/quarterly totals. Do not infer eligibility from deposit or relationship alone.
- Version federal and Minnesota rules by tax year with official source links and review date; unknown or stale rules require review. Alert for self-employment net earnings approaching $400, dependent filing requirements including unearned income, FICA/FUTA and withholding exceptions by age/entity/occupation, household employer thresholds and forms, W-2/W-4, Schedule C/SE/H, estimated taxes, state payroll/child labor requirements. Distinguish payer obligations from child obligations; no automatic withholding or filing. Require eligibility review before including uncertain compensation in Roth top-up; self-employment compensation adjusted for deductible SE tax and applicable deductions. Annual IRA limit and excess contribution checks including external contributions. Track warning acknowledgement, resolution, supporting documents and year-end checklist; export audit history. Avoid storing SSNs. Sources: https://www.irs.gov/publications/p15 https://www.irs.gov/publications/p926 https://www.irs.gov/publications/p590a https://www.irs.gov/publications/p929 . Validate rules and tests before enabling production.

### Tax Compliance & Action Center (approved)
- Capture age, payer relationship, employment classification (employee/self-employed/uncertain), employer entity, gross wages, withholding, expenses, net earnings, other annual income and outside IRA contributions. Flag uncertain eligibility before Roth funding.
- Verify and version federal and Minnesota rules by tax year with official source links and review dates. Track FICA, FUTA, household employment thresholds, family employment exemptions, self-employment tax, income tax withholding, filing and estimated tax obligations, child labor rules, and W-2/W-4/EIN/Schedule H/C/SE as applicable. Track per-payer and aggregate thresholds as appropriate; distinguish gross receipts from eligible IRA compensation including deductible SE tax. Warn before and at thresholds; show unknown or stale rules explicitly. Sources: IRS publications 15, 926, 590-A and Schedule SE; Minnesota DOR and DLI.
- Annual action checklist with completion notes, evidence and export. No automatic withholding or filing. Test age boundaries, multiple payers, expenses, annual rollover, corrections, duplicate entries and contribution limits.
