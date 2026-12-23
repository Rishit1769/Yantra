FORCE-Task: T-F07-skill-registry-resolution
FORCE-Domain: skill-registry

# Goal
At /Users/rishitsingh/Coding /Yantra review Git/draft first. Fix concentrated approval/requirements defects in the registry. Approved 2119–2151.

# Decisions already made
The existing SkillReviewAuthority dataclass only carries caller-constructible labels; anyone holding Principal and digest can mint it. Require a host-owned verifier bound to the registry outside deserializable/request arguments, default absence refuses approval/revocation, exact action/principal/version/digest/policy needed. Revalidate after lock if async (prefer synchronous local). At resolution, requires_tools must be checked against exact current host-available tool names in addition to requested scopes and hard delivery denial. Do not infer authority from tool labels or accept caller-owned policy override for a host-facing path. Keep typed isolated resolution stable.

# Scope
Existing registry and exports/tests/docs only. Preserve other lanes/spec. Never stage/commit/push/deploy or handle credentials.

# Red first
Invented reviewer labels cannot approve, absence/negative/foreign review refuses. Missing required tool refuses before resource exposure, permitted exact graph works.

# Checks
Focused skill pytest and Ruff/Pyright.

# Parity
No executable capability extension, persistent backend or external calls.

# Reply
Actual checks, limits and LANE NOTES.
