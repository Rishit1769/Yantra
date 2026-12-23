FORCE-Task: T-F12-agent-factory
FORCE-Domain: multi-agent

# Goal
In /Users/rishitsingh/Coding /Yantra add the dynamic agent factory that validates proposed specialist agents against trusted templates. Spec dream_build.md §16.1, §16.3, §16.4 (lines 2994-3060); AC §16.4.1 bullet 1 ("A dynamically proposed specialist with unauthorized mail scope is rejected or reduced to an explicitly valid definition"). Run `git status --short` / `git log -3 --oneline` first.

# Decisions already made
- Package src/yantra/agents/ (directory exists, only __pycache__): create __init__.py and factory.py.
- Models (frozen pydantic, extra forbid): `AgentBudget{max_steps, max_model_attempts, max_tool_attempts, max_cost_micros, max_parallel, max_depth}` non-negative bounded ints; `AgentTemplate{template_id, version, role, instructions_ref, allowed_models: tuple, allowed_tools: frozenset, allowed_skills: frozenset, allowed_scopes: frozenset[str], policy_ref, max_budget: AgentBudget}` — trusted operator config; `AgentCandidate{role, instructions_ref, model_preference, requested_tools, requested_skills, requested_scopes, output_schema (bounded JSON schema dict), estimated_budget}` exactly the §16.3 fields plus requested_scopes; `AgentDefinition{definition_id, template_id, template_version, role, instructions_ref, model, tools, skills, scopes, policy_ref, budget, output_schema, digest}` immutable with sha256 digest of canonical JSON.
- `AgentFactory(templates: Mapping[str, AgentTemplate])`. `build(candidate, *, template_id, parent: ParentAuthority{tools, skills, scopes, models, remaining_budget: AgentBudget, depth}, mode: Literal["reject","reduce"]="reject") -> AgentDefinition`. Effective = intersection(template allowed, parent authority, candidate request) for tools/skills/scopes; model must be in template.allowed_models ∩ parent.models. Budget = elementwise min(candidate.estimated, template.max_budget, parent.remaining_budget); depth must be < parent max depth (parent.depth+1 <= template.max_budget.max_depth). mode reject: any requested item outside the intersection raises `AgentCandidateRejectedError` (generic message, no echo); mode reduce: drop them, and if a reduced definition has zero tools AND zero skills or empty model => reject. instructions_ref must equal template.instructions_ref or be in an explicit template allow-list (no free-text instructions creating authority). The factory never creates tool handlers, accounts or credentials; an unknown template raises.
- Bounds: role/ids `^[a-z][a-z0-9_.-]{0,63}$`, <=64 tools/skills/scopes, output_schema serialized <=16KiB, nesting <=16.

# Scope
May create/edit only: src/yantra/agents/__init__.py, src/yantra/agents/factory.py, tests/unit/test_v1_agent_factory.py, docs/architecture/multi-agent.md (new; Implemented vs Planned). Off-limits src/yantra/workflows/* (other workers), everything else, dream_build.md. Do not stage or commit.

# Red first
Tests: candidate requesting scope "mail:send" not in template → reject mode raises, reduce mode returns definition without it; parent lacking a tool the template allows → excluded; budget clamped to parent remaining; depth overflow rejected; unknown template rejected; digest deterministic and changes when tools change; model not allowed rejected.

# Checks
uv run pytest -q tests/unit/test_v1_agent_factory.py ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright

# Reply
Max 10 lines: files, test counts, then LANE NOTES:.
