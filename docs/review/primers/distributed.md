# distributed domain primer
- src/yantra/distributed/: models.py (frozen envelopes with no credentials), store.py (LeaseStore protocol plus InMemoryLeaseStore, CAS on task_id/fence/lease_id), coordinator.py (enroll, claim, heartbeat, authorize_effect, settle, expire, reconcile), postgres_store.py (wire adapter to persistence-service coordination routes).
- Invariants: fences strictly increase per task. A stale fence gets a typed rejection. An in-flight effect on lease loss becomes OUTCOME_UNKNOWN and blocks reassignment until reconciled. A claim requires worker owner == task owner (reason owner_mismatch).
- Tests: tests/unit/test_v1_distributed.py (TEST_OWNER shared fixture owner), test_v1_distributed_store_parity.py (live arm needs YANTRA_FIXTURE_POSTGRES_URL; run via scripts/verify-postgres-fixture.sh), tests/security/test_cross_owner.py.
- PG: migration 20261202070000_distributed_coordination. Never edit older migrations.
