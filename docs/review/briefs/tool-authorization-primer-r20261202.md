Domain: tool-authorization
Approved spec: 7166dd3e059e538f6a0e59351564890f0d827d3500068fbce38cbe5db3431f99
dream_build.md:1755–1885 · Typed tool registration, dispatch authorization, exact approvals and effect-class policy
Initial scope: src/yantra/tools/base.py, src/yantra/tools/registry.py, src/yantra/tools/executor.py, tests/unit/test_v1_tool_contract.py, docs/architecture/tool-contract.md
Use the approved task's acceptance checks and verify current state before implementation.

F05 registration contract verified at e88d292. ToolDefinition has immutable integer version (default 1) and canonical payload limits. Registry preserves unversioned name lookup and can resolve an exact version or export an explicit selected subset. One active registration per name. Provider schemas carry description and parameters, not authority metadata. Executor checks raw and validated arguments before dispatch and bounds results after validation for both trusted boundaries. Engine approval currently uses process-local definition identity and argument digest; live epochs, exact principal/account/resource binding and durable effect settlement are separate work. Focused tests: tests/unit/test_v1_tool_contract.py and tests/unit/test_tool_policy.py.

F05 exact grants in src/yantra/tools/policy.py are an opt-in host evaluator. GrantProposal and tool grants use the same strict integer version as ToolDefinition. The evaluator intersects applicable current-epoch sources for the exact account, resource and effect. Account-scoped calls require connector grants. Custom policy cannot remove required sources, minimum approval, durability or isolation. The versioned canonical proposal digest is only a component of a full dispatch binding: the engine must also bind owner, execution identity, live authority and expiry and use durable settlement for external effects. Tests: tests/unit/test_v1_tool_grants.py and tests/unit/test_tool_policy.py.


Optional exact resolver in engine receives a detached validated argument snapshot, exact version and original argument digest. Runtime intersects exact policy with legacy constraints and revalidates after approvals/scheduler waits. The current engine denies exact privileged effects and effects requiring durable settlement until those boundaries exist.


Trusted approval callback receives bounded preview from actual validated arguments. Signed claims pin approved execution ID, approval expiry and validated argument digest; executor checks before handler. Legacy trusted callbacks may omit explicit approver metadata. P05 still owns durable attempt authorization and replay settlement; independent OS UI belongs to host interfaces.
