Domain: controlled-interaction
Approved spec: 7166dd3e059e538f6a0e59351564890f0d827d3500068fbce38cbe5db3431f99
dream_build.md:1889–2073 · Restricted workers and scoped filesystem, process, browser and controlled desktop adapters
dream_build.md:755–762 · Enforce draft-only email throughout the product
Initial scope: src/yantra/tools/interaction.py, tests/unit/test_v1_interaction.py, docs/security/controlled-interaction.md
Use the approved task's acceptance checks and verify current state before implementation.

Controlled interaction in src/yantra/tools/interaction.py distinguishes browser and desktop, requires observed target/state, owner, lifecycle revisions and platform controls. Consequential previews bind an action digest and authorized owner; only observations can be dispatch-eligible. No live browser or desktop action is enabled by this module.


Controlled observation tools register explicit owner-bound read-only handlers against a trusted backend and one active evidence ID/revision. Rechecks occur before the backend acts and before releasing text; a refreshed controller requires fresh registration. Real backend and platform evidence remain required before advertising support.
