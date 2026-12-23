Domain: effect-recovery
Approved spec: 7166dd3e059e538f6a0e59351564890f0d827d3500068fbce38cbe5db3431f99
dream_build.md:2236–2626 · Default SQLite, explicit in-memory state and optional Prisma/PostgreSQL through the shared persistence port
dream_build.md:2634–2776 · Durable effect recovery, safe checkpoint/resume, reconciliation and bounded retries
Initial scope: src/yantra/storage/effect_contract.py, tests/unit/test_v1_effect_contract.py, docs/architecture/effect-journal-contract.md
Use the approved task's acceptance checks and verify current state before implementation.

Durable A/B/C transaction contracts bind owner/tenant/run/task/account, proposal, stable effect ID, attempt identity, expiry and fence. Preserve exact request/receipt digests including retry authority and continuation. A claim reference is not permission until transactions commit; reconcile unknown attempt results without blind replay.


Transaction A lives in effect_sql.py and uses the typed effect_contract. Keep owner/tenant, immutable proposal digest, trusted policy epoch/clock, live lease and one consumed approval bound to the actual invocation. Retry requires stored authority and PRE_DISPATCH_FAILED evidence. Journal migrations, lifecycle and fresh writer-transaction authority sampling remain integration obligations. Test tests/unit/test_v1_effect_sql_authorize.py.


Transaction B reconstructs the persisted claim, samples trusted authority under BEGIN IMMEDIATE, checks the live fence, and commits one redemption plus outbound intent and audit. The sampler must be local and bounded. Retried redemption returns a conflict after any committed redemption. Tests in tests/unit/test_v1_effect_sql_redeem.py. Transaction C, integration and fresh authority sampling in A remain separate.


Transaction C commits exact scoped receipt and observation with event and cursor CAS. It preserves evidence after authority changes and freezes cursor on stale/uncertain outcomes. Identical request replays the same committed receipt without new writes. A batch may advance only one exact persisted proposal slot. Tests in tests/unit/test_v1_effect_sql_settle.py. Runtime writer/approval lifecycle, reconciliation and restore fencing remain separate.


A accepts a bounded host-local authority sampler called under BEGIN IMMEDIATE. Persisted authorization times derive from trusted time, and caller authorized_at remains in the evidence digest. Effect target and operation must equal trusted proposal resource and exact tool_name. Keep internal holds and main writer integration separate.


Before B, exact claimed attempt plus absence of intent can commit trusted predispatch failure and revoke redemption. A requires matching dedicated proof and originally persisted retry authority. This path never relabels a redeemed attempt. Tests in tests/unit/test_v1_effect_sql_predispatch.py. The main SQLite writer integration and proof/reconciliation beyond B remain separate.


persist_trusted_approval bridges complete trusted ApprovalRequest/ApprovalDecision plus exact scoped EffectBinding into a single-use digest-only row. provision_lease_fence rotates owner/run tokens monotonically. Journal schema v6 includes approval provenance; when integrating create all tables as a checked additive main-ledger migration. Runtime trust source and original retry grant provisioning remain separate.


read_effect_recovery_evidence reads one bounded idle SQLite snapshot by authenticated owner/tenant/run. Missing or contradictory rows fail closed. Accepted remains unconfirmed; after B without a receipt is unresolved; trusted before-B proof can classify no external request. Tests in tests/unit/test_v1_effect_recovery_evidence.py. Mapping to retained evidence and live provider reconciliation remain follow-up.


propose_journal_recovery maps already verified exact scoped SQL journal snapshots into propose_recovery. Historical grants never become current permissions. Accepted, unknown, and in-flight states hold admission. Actual live lifecycle read, new run CAS and reconciliation remain separate.


Transaction A may persist a trusted host-verified OriginalRetryGrant only with first authorization, exact effect scope/digest/expiry/policy and approval debit. Attempt and event evidence includes grant digest. Retried A only validates previously persisted authority and exact predispatch proof. Writer wrapper and real host authorization still need explicit forwarding.


DurableEffectCoordinator is a trusted host seam. Exact A/B commits and intent idempotency reference precede the bounded async executor; known results require exact confirmed C. Cancellation/timeout and invalid executor or C results fail conservatively without hidden retries. Runtime exact-dispatch composition is still separate.


The exact LocalHost journal and prepared per-invocation executor are required for durable engine dispatch. Possible transaction B without a confirmed known settlement terminates the run as OUTCOME_UNKNOWN before any sibling tool or later model turn.


Recovery proposals with reconciliation require a separate host verifier keyed to exact canonical journal snapshot, owner/tenant/run/task, epoch and evidence digests. Evidence inputs cannot assert trust. Unknown/accepted or outbound unsettled need authorized evidence; normal no-reconciliation calls preserve behavior. Original run stays closed and new run gets explicit budget. Host verifier composition pending. Test tests/unit/test_v1_recovery_journal_admission.py.


LocalHost recovery composes explicit same-host protected checkpoint, lifecycle/journal readers and current evidence source. Requests only identify checkpoint/new run and allocation. Fresh authority before/after current evidence read is compared; final clock governs admission. Nothing reopens or dispatches. Actual default SQLite composition pending. Test tests/unit/test_v1_host_recovery.py.
