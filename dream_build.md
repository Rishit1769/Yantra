**Status:** APPROVED


ENGINEERING DESIGN AUTHORITY
VERSION 1.0.0
YANTRA
Master Architecture
and Feature Specification
Model-agnostic agent harness and orchestration platform
SDK / CLI / TUI
Desktop / Remote
YANTRA
Execution authority
Providers / Tools
Connectors / Storage
Document type
Normative product and technical design specification
Scope
Complete v1.0.0 target behavior and component contracts
License direction
Apache-2.0 (software)
Canonical repository
https://github.com/Rishit1769/Yantra
Specification revision
26 November 2026 / final architecture hardening

![](dream_build_assets/image-dkvvzrmjqxzsizedvtium.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Reading this specification
This document defines the product target, not a progress report. It describes the behavior, architecture,
and verification criteria for YANTRA v1.0.0. Normative words MUST, MUST NOT, SHOULD and
MAY indicate required, prohibited, recommended and optional behavior. Example commands, API
routes, field names and configurations are proposed interface contracts, not a claim that a particular
external service grants access or that a package has been published. The exact names can be normalized
during implementation without changing the described semantics.
The scope is anchored in the project repository’s architectural documents and the explicitly discussed
dream build: provider-neutral runtime, secure tools, skills, context, memory, durable orchestration,
developer interfaces, adaptive evaluation, Google and Microsoft mail/calendar connections (Google
official MCP, Microsoft Graph), and Discord/Telegram remote operation.
Optional services are
replaceable; an offline core must never require an official hosted service. See the source and external
dependency notes in the final appendix.
Design authority: the runtime owns authorization and effects; the model proposes. External content
is untrusted. All execution is bounded. Every user-visible success requires evidence. A user can
control a running instance from a phone without exposing inbound ports or configuring a bot or cloud
application in the official connection mode.
Architecture & feature contract
i

![](dream_build_assets/image-bmayfiqirscimwhjbfwct.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Contents
Reading this specification
i
1
Product definition and scope
1
1.1
Purpose and non-goals . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
1
1.2
Complete feature catalogue
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
1
1.3
Scope boundaries and product promises . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
2
1.4
Unified product identity and capability contract . . . . . . . . . . . . . . . . . . . . . . . . . . . .
2
1.5
Representative product experiences . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
3
1.6
Binding scope change: draft-only email . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
3
2
System architecture and dependency boundaries
3
2.1
Logical system view
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
3
2.2
Component ownership . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
3
2.3
Technology decisions . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
4
2.4
Lazy component activation and bounded lifecycle . . . . . . . . . . . . . . . . . . . . . . . . . . .
4
2.5
Deployment-neutral dependency rules
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
5
2.6
Modular monolith and dependency ownership . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
5
3
Typed contracts and identity model
6
3.1
Identifiers and ownership
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
6
3.2
Canonical message and model contracts
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
7
3.3
Serialization, compatibility and errors
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
7
3.4
Unified lineage envelope and configuration epochs . . . . . . . . . . . . . . . . . . . . . . . . . . .
7
4
Agent execution kernel
8
4.1
Run lifecycle
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
8
4.2
Exact run and task state machines . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
8
4.3
Continuation and terminal semantics . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
9
4.4
Loop algorithm and invariants . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
10
4.5
Host resource admission and feedback control . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
10
4.6
Budget accounting . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
11
4.7
Deadlock-free admission and resource control . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
12
5
Universal model gateway
13
5.1
Adapter architecture . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
13
5.2
Provider protocol and entitlement verification . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
14
5.3
Capability negotiation and model catalog
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
14
5.4
Streaming, normalization and transport . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
15
5.5
Failure semantics and cost . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
15
5.6
Transport, breaker and account accounting
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
15
6
Model routing and adaptive selection
16
6.1
Routing pipeline
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
16
6.2
Lightweight routing and shared transport
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
16
6.3
Evidence-guided ranking . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
16
6.4
Fallback and accounting . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
17
6.5
Deterministic scoring and cross-provider continuation . . . . . . . . . . . . . . . . . . . . . . . . .
17
7
Context compilation and memory retrieval
18
7.1
Context hierarchy and provenance
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
18
7.2
Token budget and trimming . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
18
7.3
Bounded compilation and reuse . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
18
7.4
Retrieval and safe representation . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
18
7.5
Selective schema exposure and cache invalidation . . . . . . . . . . . . . . . . . . . . . . . . . . .
19
8
Tool registry, policy and trusted approvals
19
8.1
Tool contract and registry . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
19
8.2
Authorization pipeline . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
20
Architecture & feature contract
ii

![](dream_build_assets/image-dakxendbzpoeaeiondszc.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
8.3
Approval protocol . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
20
8.4
Effect classes and default policy . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
20
8.5
Delivery prohibition and bounded draft grants
. . . . . . . . . . . . . . . . . . . . . . . . . . . .
21
9
Worker execution, host tools and isolation
22
9.1
Execution classes and isolation
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
22
9.2
Verified cross-platform isolation contract . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
22
9.3
Local filesystem and coding tools . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
23
9.4
HTTP extraction and browser tools
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
23
9.5
Browser resource lifecycle
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
24
9.6
Controlled computer operations . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
24
9.7
Workspace concurrency and verified host isolation . . . . . . . . . . . . . . . . . . . . . . . . . . .
24
10 Skill engine and extensible tool ecosystem
25
10.1 Skill package and registry . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
25
10.2 Validation, resolution and permissions . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
26
10.3 Skill registry resource limits . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
26
10.4 Discovery, builder and skill acquisition . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
26
11 MCP and external tool adapters
27
11.1 Common adapter boundary . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
27
11.2 Protocol and lifecycle
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
27
11.3 Adapter contract . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
27
11.4 Version-specific MCP negotiation and server requests . . . . . . . . . . . . . . . . . . . . . . . . .
28
12 Unified persistence and relational architecture
28
12.1 Storage modes and ownership . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
28
12.2 SQLite implementation and operational limits . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
29
12.3 Logical relational model . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
30
12.4 Relationship and transaction design
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
31
12.5 Durable effect journal and relational constraints . . . . . . . . . . . . . . . . . . . . . . . . . . . .
31
12.6 Versioned API surface . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
32
12.7 Reliability, migrations and retention
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
32
12.8 SQLite durability, artifact consistency and emergency reserve . . . . . . . . . . . . . . . . . . . .
33
12.9 Optional PostgreSQL decision record . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
33
13 Recovery, fault tolerance and cancellation
34
13.1 Safe checkpoint and resume . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
34
13.2 Failure and retry decision matrix . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
34
13.3 Reconciliation, compensation and replanning
. . . . . . . . . . . . . . . . . . . . . . . . . . . . .
34
13.4 Effect, attempt, approval and dispatch state contracts . . . . . . . . . . . . . . . . . . . . . . . .
35
14 Memory architecture and retention
36
14.1 Memory classes and storage . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
36
14.2 Record and search contract
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
36
14.3 Keyword-first retrieval and retention . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
37
14.4 Correction, forgetting and data minimization
. . . . . . . . . . . . . . . . . . . . . . . . . . . . .
37
14.5 Lineage-aware deletion and recovery limits . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
37
15 Workflow engine, scheduling and execution graphs
38
15.1 Workflow definition and validation
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
38
15.2 Graph scheduling and execution semantics . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
38
15.3 Event-driven schedule admission
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
39
15.4 Recurring tasks and notifications . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
39
15.5 Workflow results and effect handling . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
39
15.6 Occurrence identity and sleep/wake correctness . . . . . . . . . . . . . . . . . . . . . . . . . . . .
39
16 Multi-agent orchestration and dynamic agent factory
40
16.1 Agent roles and task topology . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
40
16.2 Logical agents and host-wide limits . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
40
16.3 Task assignment and communication . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
40
16.4 Budget and authority propagation
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
41
Architecture & feature contract
iii

![](dream_build_assets/image-cslojwszovqyqxuhzkwvv.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
16.5 Join, cancellation and workspace ownership . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
41
17 YANTRA Connect: unified account and connector layer
42
17.1 One-click connection product contract . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
42
17.2 Google Workspace agentic policy and connector gates
. . . . . . . . . . . . . . . . . . . . . . . .
42
17.3 Native-first design and optional OAuth broker . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
43
17.4 Headless account connection . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
43
17.5 Account identity and lifecycle . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
44
17.6 Connector adapter, permissions and errors . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
44
17.7 Data processing and public app verification . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
44
17.8 Official quota coordination and operational cost . . . . . . . . . . . . . . . . . . . . . . . . . . . .
45
18 Gmail connector: mail operations end to end
46
18.1 Gmail scope and operation mapping . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
46
18.2 Read, compose and review flow . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
46
18.3 Gmail verification . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
47
19 Outlook mail connector: Microsoft Graph
48
19.1 Authorization and account selection
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
48
19.2 Normalized draft execution and recovery . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
48
19.3 Outlook verification
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
49
20 Google Calendar and Microsoft Calendar connectors
49
20.1 Unified calendar contract
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
49
20.2 Provider operation mapping . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
49
20.3 Google MCP capability and approval boundary . . . . . . . . . . . . . . . . . . . . . . . . . . . .
50
20.4 Event creation, update and invitation flow . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
50
20.5 Cross-provider meeting orchestration . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
51
21 YANTRA Remote: official bot and instance relay architecture
51
21.1 Product behavior and trust boundary
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
51
21.2 Pairing protocol and instance selection . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
52
21.3 Remote message and relay contracts . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
52
21.4 Connectivity, delivery and offline behavior . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
52
21.5 Relay compromise, transport and approval trust
. . . . . . . . . . . . . . . . . . . . . . . . . . .
53
21.6 Relay deployment, metadata and scale . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
53
21.7 Compromised relay and bounded delivery . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
53
22 Telegram and Discord channel implementations
54
22.1 Telegram Bot API adapter . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
54
22.2 Discord application/bot adapter
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
54
22.3 Shared channel behavior . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
55
22.4 Independent approval and relay-compromise boundary . . . . . . . . . . . . . . . . . . . . . . . .
55
23 SDK, CLI, TUI, desktop and inspector
56
23.1 One runtime, multiple entry points . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
56
23.2 Host runtime service and desktop selection . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
56
23.3 Illustrative SDK surface . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
57
23.4 Command and interface catalogue
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
57
23.5 Interface security and usability . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
57
23.6 Local instance ownership, startup and update coordination
. . . . . . . . . . . . . . . . . . . . .
58
24 Observability, diagnostics and evaluation
59
24.1 Events and operational telemetry . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
59
24.2 Evaluation architecture
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
59
24.3 Evaluation admission and adaptation limits . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
60
24.4 Measurement validity
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
60
24.5 Event streams, backpressure and resynchronization . . . . . . . . . . . . . . . . . . . . . . . . . .
60
25 Evidence-guided adaptation and learning
61
25.1 Controlled adaptation architecture . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
61
25.2 Evidence, candidate lifecycle and rollback . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
61
Architecture & feature contract
iv

![](dream_build_assets/image-bphlioauodeegoexixpcx.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
26 Distributed workers and deployment topologies
62
26.1 Supported deployment configurations . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
62
26.2 Distributed task coordination . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
62
26.3 Network and infrastructure layout
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
63
26.4 Configuration and operations . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
63
26.5 Fencing, configuration precedence and vaults
. . . . . . . . . . . . . . . . . . . . . . . . . . . . .
64
27 End-to-end security, privacy and failure model
64
27.1 Threat model and residual risk . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
64
27.2 Authorization decision points . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
65
27.3 Secrets and data handling . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
65
27.4 Failure handling and security acceptance . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
65
27.5 Cross-cutting hardening threat register . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
66
28 Integrated reference execution scenarios
67
28.1 Scenario A: local coding and verification . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
67
28.2 Scenario B: phone-based email and calendar assistant
. . . . . . . . . . . . . . . . . . . . . . . .
67
28.3 Scenario C: scheduled workflow and recovery
. . . . . . . . . . . . . . . . . . . . . . . . . . . . .
67
28.4 Scenario D: evaluated strategy and skill reuse . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
68
29 Release contract and verification matrix
68
29.1 Distribution, compatibility and installation
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
68
29.2 Cross-platform capability matrix . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
68
29.3 Performance acceptance targets and measurement
. . . . . . . . . . . . . . . . . . . . . . . . . .
69
29.4 Verification by feature family . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
70
29.5 Verification levels and acceptance rules . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
71
29.6 Public release quality invariants . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
71
29.7 Extended benchmark protocol and proposed thresholds
. . . . . . . . . . . . . . . . . . . . . . .
71
29.8 Supply-chain and distribution acceptance
. . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
72
29.9 Internal implementation dependency order . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
73
A Design references and external dependency notes
73
A.1 Canonical project design references . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
73
A.2 Official provider reference links . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
74
A.3 Additional official references (reviewed 26 November 2026) . . . . . . . . . . . . . . . . . . . . . .
75
A.4 External dependencies and unresolved release decisions . . . . . . . . . . . . . . . . . . . . . . . .
75
A.5 Decision status and unresolved prototype register . . . . . . . . . . . . . . . . . . . . . . . . . . .
76
A.6 Design assumptions requiring confirmation . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
76
B Glossary and cross-cutting contract index
77
B.1
Contract summary . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .
78
Architecture & feature contract
v

![](dream_build_assets/image-ddzidknopkzpffwnfgehg.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
CHAPTER 1
Product definition and scope
1.1 Purpose and non-goals
YANTRA is a developer-controlled agent harness: a runtime that translates an objective into bounded
model requests, independently authorized tool invocations, observations, recoverable execution state
and verified outcomes. Applications may embed the Python SDK or use the same runtime through CLI,
TUI, desktop and remote chat. YANTRA does not train a foundation model, replace the underlying
provider, or guarantee correctness of generated reasoning. It is general purpose; coding, research,
data analysis and personal productivity are applications of the same engine rather than separate
orchestration frameworks.
Local-first means the core can run using SQLite durable local state (or explicitly ephemeral in-memory
state), local tools and a compatible local model or deterministic mock. Cloud inference, distributed
storage, chat relays and external account integrations are explicit dependencies when selected. A user
controls the host, model credentials, connector grants and data retention. The official remote relay
and one-click account registration offer convenience, not a mandatory YANTRA-operated account for
local operation.
1.2 Complete feature catalogue
ID / subsys-
tem
v1.0.0 capability
Boundary
F01 Core
Resource-aware shared asynchronous model-tool
loop; sessions, run/task identities, state, events,
cancellation and finite budgets.
One execution authority;
no implicit effects.
F02 Gateway
Cloud/local adapters, capability discovery, stream-
ing, normalized response, error, usage and cost
estimates.
Provider-specific support
is explicitly negotiated.
F03 Routing
Manual, deterministic and evidence-guided adap-
tive selection; explicit fallback.
No unapproved data
transfer or spend.
F04 Context
Instruction hierarchy, bounded history, skill re-
sources, memory and observations.
Provenance and token lim-
its; no private reasoning
disclosure.
F05 Tools
Typed registry, schema validation, scoped dispatch,
approvals, controlled local and remote adapters.
Independent policy evalua-
tion for every effect.
F06 Execution
isolation
Restricted worker; genuine isolation for untrusted
code, local files, code execution, web/browser and
controlled computer operations.
No blanket host or shell
privileges.
F07 Skills
Versioned manifests, local/imported discovery, re-
view, resolution and reusable instructions; learning
candidates.
Skills are not authority
and not trusted code.
F08 Storage
Default SQLite durability; ephemeral memory;
optional TypeScript/Prisma/PostgreSQL.
Same domain port; back-
end capabilities differ.
F09 Recovery
Safe checkpoints, bounded retries, replanning, rec-
onciliation and explicit compensation.
No universal exactly-once
or rollback promise.
F10 Memory
Working, episodic, semantic, procedural; keyword
retrieval and optional pgvector.
User-scoped, consented
retention and deletion.
Architecture & feature contract
1

![](dream_build_assets/image-dafomykjehthdpgacewca.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
ID / subsys-
tem
v1.0.0 capability
Boundary
F11 Workflows
Sequential, conditional, parallel and dependency-
based DAG tasks; finite repeats and scheduling.
No unbounded graph or
budget.
F12 Agents
Specialized agents, dynamic factory, bounded dele-
gation and shared objectives.
No child can escalate per-
missions.
F13 Integrations
Extensible connector and MCP tool contracts;
official Google Workspace MCP and Microsoft
Graph for draft-only mail/calendar.
Only authorized account
and scope.
F14 Remote
Discord and Telegram official bots, pairing, out-
bound relay, commands, status, files, voice input,
approvals and cancellation.
Host awake/online; chat is
not an E2E private chan-
nel.
F15 Interfaces
Python SDK, CLI, TUI, desktop interface; op-
tional independent inspector.
All share contracts and
policy.
F16 Operations
Structured events/logging, traces, costs, diagnos-
tics, health and inspection.
Redacted and opt-in ex-
porters.
F17 Evaluation
Reproducible offline/live-opt-in benchmark cases,
quality, reliability, latency and cost.
No invented success met-
ric or hidden live charges.
F18 Adaptation
Evidence-guided routing, context/recovery strate-
gies, workflow improvement and reviewed skill
acquisition.
Bounded, auditable, re-
versible configurations.
F19 Distribution
Versioned Python wheel/sdist, CLI, desktop
builds, docs, cross-platform verification and op-
tional deployment.
Artifact provenance and
platform claims tested.
F20 Distributed
operation
Optional workers with leases, fenced writes, cancel-
lation and constrained coordination.
Single authoritative state
writer; Redis optional.
1.3 Scope boundaries and product promises
First-party account integrations are Gmail, Google Calendar, Outlook mail and Microsoft Calendar.
Discord and Telegram are remote interaction channels; their messaging adapters do not turn every
server or group into a trusted principal. GitHub and other external applications may be accessed
through explicitly configured tools or MCP connectors, without promising first-party one-click support.
The connector contract is extensible; additional named services are not required v1.0.0 integrations.
Invariant. No hosted model training, arbitrary autonomous privilege escalation, universal
UI automation guarantee, independent marketplace, mandatory cloud control plane or new
provider is implied by the target feature list.
1.4 Unified product identity and capability contract
One codebase, one product identity, one release version, one core runtime, one public SDK, one
feature catalogue and one configuration schema apply everywhere. OS-specific artifacts are packaging
necessities, not separate products. Hardware influences admission, concurrency and lazy resource
activation, never edition or entitlement. A missing optional dependency or unverified isolation backend
yields a precise capability diagnostic and supported installation instructions. There are no hardware
tiers or named execution profiles. The same workflow graph and authorization semantics apply when
tasks must be serialized. No mandatory GPU, container, external database or hosted YANTRA service
is needed for the core. Official one-click integrations and remote access depend on their respective
external providers.
Architecture & feature contract
2

![](dream_build_assets/image-ditflyjxapcmscllejglj.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
1.5 Representative product experiences
• A developer installs the SDK, registers an agent and selected tools, executes an objective, receives a
typed result and inspects trace evidence.
• A local user chooses a model, connects personal and work mail accounts, schedules an event with
explicit calendar and attendee selection, approves a reply and observes its provider receipt.
• A user pairs Discord or Telegram, sends a task from a phone, follows status, requests independent
approval for a specific action and receives a bounded result while the host is online.
• A researcher runs reproducible agent evaluations, compares strategies and approves a new routing
configuration without altering the security policy.
1.6 Binding scope change: draft-only email
Email is read, search, summarize, attachment retrieval where supported, compose, and authorized
draft persistence only. Every delivery operation is excluded, including scheduled sends, automated
replies/forwards, bulk campaigns, SMTP, delivery after approval, and delivery through alternative
connectors or host automation. Final send is exclusively a manual action in the provider UI. No
email-delivery override exists in any configuration, skill, approval, SDK or product edition. Calendar
invitations retain separate explicit calendar authorization. The existing 20 feature families remain
unchanged in identity; F13 is intentionally narrowed to draft-only email.
CHAPTER 2
System architecture and dependency
boundaries
2.1 Logical system view
SDK / CLI / TUI
Desktop and inspector
Discord / Telegram
Remote relay
OAuth provider login
Credential vault
PYTHON RUNTIME: typed contracts, state, budgets, context, workflow / agent coordination
Model gateway
Routing / adapters
Policy / approval
Tool registry / execution
Persistence port
Events / memory
Cloud / local models
Local tools / MCP
Workers / Connect
SQLite (default) / memory
Optional Prisma
/ PostgreSQL
Logical dependency graph. Optional external services do not own execution authority.
2.2 Component ownership
Architecture & feature contract
3

![](dream_build_assets/image-bqhkuinzbrpebqfhsfira.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Component
Owns
Must not own
Core SDK/contracts
Immutable definitions, schemas, pub-
lic protocols, normalized errors.
Provider-specific secrets or
database schema.
Runtime kernel
Run state, budgets, context, loop,
events and cancellation.
Provider-specific protocol or UI
state.
Gateway / router
Adapter discovery, capabilities, trans-
port, routing and usage.
Tool permission decisions.
Security / tools
Policy, approvals, bound dispatch,
validated execution.
Model interpretation as authoriza-
tion.
Persistence port
Domain port; SQLite, memory, or
versioned HTTP adapter.
Backend-specific details outside
adapter.
Persistence service
Authenticated API, transactions,
schema, migrations, tenant filters.
Model execution, tool decisions or
raw credential storage.
Connect
OAuth/account lifecycle and scoped
adapter tools.
Draft-only email; independently
authorized calendar effects and
data exports.
Remote relay
External channel verification, pairing,
routing, ephemeral delivery.
Model keys, mail tokens, privi-
leged host actions.
Inspector / clients
Presentation, trusted caller input and
approval UI.
Direct database mutation or by-
pass of runtime.
Evaluation and learn-
ing
Evidence, comparison and reviewed
candidate strategy.
Self-modification of security or
production configuration.
2.3 Technology decisions
The runtime uses Python 3.12+ and asyncio, typed Protocol contracts, Pydantic v2 and HTTPX.
Packaging and engineering use uv, Hatchling, Ruff, strict Pyright, pytest, pytest-asyncio and Hypothesis.
Default local persistence uses SQLite through a bounded asynchronous adapter; the optional distributed
persistence service uses TypeScript, Prisma Client/Migrate and PostgreSQL. pgvector and Redis are
optional. HTTP/JSON over authenticated TLS is the cross-language boundary. Browser tools use
HTTPX, Beautiful Soup and Playwright. OpenTelemetry and structured logs provide optional telemetry
export, with Prometheus/Grafana as optional monitoring. The optional inspector may use Next.js,
TypeScript and Tailwind if justified by implementation benchmarks. Documentation uses MkDocs
Material and Mermaid; infrastructure uses Docker and GitHub Actions. Desktop presentation uses a
lightweight system-webview candidate such as Tauri, subject to comparative benchmarks; the inspector
is optional and no permanent Next.js server is required.
2.4 Lazy component activation and bounded lifecycle
The host starts only configuration validation, local identity, persistence adapter, scheduler, event
dispatcher and lightweight registry metadata. Lazy factories acquire provider clients, browser workers,
MCP sessions, connector clients, embedding providers, vector retrieval, evaluation workers, telemetry
exporters, remote sockets, desktop components and heavy document dependencies after capability
check and task admission. Factory initialization is single-flight per owner/configuration key; a failed
initialization releases reservations and returns a typed diagnostic. Leases track active users; idle timeout
closes connections and releases caches only when reference count reaches zero. Shutdown cancels
pending initialization, drains bounded queues and closes resources in dependency order. Registry
manifests are cheap metadata, not eager imports. Optional packages install from version-locked
documented extras; missing Node.js, Chromium, Docker, Redis or Grafana does not prevent startup.
Architecture & feature contract
4

![](dream_build_assets/image-pgeqttazebzhrchlnwjw.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Read config and ca-
pability metadata
Admit task and
reserve resources
Resolve lazy de-
pendency factory
Initialize or reuse
scoped resource
Execute and release lease
Idle timeout or
shutdown cleanup
Lazy activation and lifecycle; initialization shares the same admission budget.
2.5 Deployment-neutral dependency rules
• Applications import public SDK contracts; adapters implement ports, not the reverse.
• Pure offline core has embedded SQLite by default and no external database, relay, browser or teleme-
try dependency. Optional imports fail with a typed missing-feature error and install instructions.
• Secrets are passed by credential references; no cross-component raw token serialization.
• Only the runtime dispatch path can enter tool execution. UI, scheduler, MCP and connectors call
that path.
• Durable state transitions are serialized per run. Transient stream deltas remain local; durable
transactions occur at safe boundaries and effect recording points.
2.6 Modular monolith and dependency ownership
Keep one Python/asyncio execution authority, embedded SQLite, typed local ports and one configura-
tion/authorization model. Essential modules load only the core contracts, scheduler, policy, persistence,
keyword retrieval, local IPC and configured model transport. Provider, browser, MCP, connectors,
remote, vector, evaluation, telemetry, desktop and distributed components activate independently on
demand. No mandatory microservice, Node.js, GPU, Docker, Redis, Chromium or external database.
Each resource owner implements a single-flight keyed factory: UNINITIALIZED -> INITIALIZING
-> READY -> DRAINING -> CLOSED, or FAILED with bounded retry. Key by account, trust
domain, transport and configuration version. Reserve resource demand before creation; concurrent
callers await one shared future without holding execution permits. Leases reference-count active users;
cancellation releases only that caller’s lease. Idle eviction requires zero leases and compare-and-set
generation; shutdown denies acquisition, drains in bounded time, closes children before parents, and
reports unresolved work. Limit concurrent factory entries, cached bytes, sockets, subprocesses and
threads. Measure actual startup, retained bytes and cleanup failures; no indefinite retries or eager
optional imports.
Component
Ownership / cost / necessity
Core + SQLite
Essential; one process and bounded writer; no external service;
fail closed on critical commit failure.
Gateway / context
Shared scoped pools and bounded cache; adapters lazy; close idle
sockets and invalidate on account change.
Browser / isolation
Optional workload-scoped workers; process-tree budget, trusted
boundaries; deny if unavailable.
MCP / Connect
Optional account/server-scoped clients; bounded sessions and
tools; provider denial affects only capability.
Remote relay / OAuth bro-
ker
Optional hosted convenience; no inference or agent execution;
quota/availability and trust dependencies.
Desktop / inspector
Optional client; no duplicate kernel; benchmark system webview
and accessibility.
Architecture & feature contract
5

![](dream_build_assets/image-dmhzxlrmciifhlncuuqyx.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Component
Ownership / cost / necessity
PostgreSQL / Redis / vec-
tor
Optional distributed persistence/coordination or retrieval; no
baseline dependency; avoid Redis unless lease/queue evidence
justifies it.
Evaluation / adaptation
Optional bounded workload; deterministic first; defer when pres-
sure rises.
CHAPTER 3
Typed contracts and identity model
3.1 Identifiers and ownership
Every resource belongs to an authenticated owner; deployments that serve multiple owners also carry a
tenant identifier. In a single-user local instance the OS-authenticated owner is the effective tenant.
IDs are opaque globally unique identifiers and never grant access. An authenticated principal contains
owner, tenant, instance, channel/device, granted policy and trust level; it is injected by the host, not
supplied by a model. UTC timestamps are used internally with explicit IANA time zones for user
calendar and scheduling semantics.
Contract
Required fields
Semantics
AgentDefinition
agent_id, version, instructions_ref,
model_preference, tool_refs, skill_refs,
policy_ref, budget
Immutable snapshot per run;
no runtime mutation.
Session
session_id, owner_id, version, retention,
created_at
Conversation grouping; sepa-
rate runs can share authorized
history.
Run
run_id, session_id, definition_version,
status, state_version, deadline, budget,
event_cursor
One invocation; terminal states
immutable.
Task
task_id, parent_task_id, run_id, objec-
tive, constraints, depth, allocation
Delegation graph with explicit
bounded parent edges.
Invocation
invocation_id, kind, request_hash, at-
tempt, deadline
One external attempt; never
reuse across retries.
ToolExecution
execution_id, invocation_id,
tool_version, account_ref, input_digest,
status, receipt
Binds effect evidence to exact
action.
Approval
approval_id, principal_id, execution_id,
proposal_hash, expires_at, decision,
consumed_at
One-time authorization for im-
mutable action.
Event
event_id, run_id, seq, type, time, actor,
payload_version, redacted_payload
Ordered per run; append-only
where retained.
ArtifactRef
artifact_id, owner, media_type, size,
digest, storage_ref, retention
Bounded attachment or gen-
erated output; never implicit
public access.
Checkpoint
checkpoint_id, run_id, state_version,
event_cursor, definition_ref,
state_digest
Consistent safe resume bound-
ary.
Architecture & feature contract
6

![](dream_build_assets/image-dqzkgprpmcqolsjtejptx.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
3.2 Canonical message and model contracts
Message { id, role, content: ContentBlock[], provenance, created_at }
ContentBlock = Text | StructuredData | MediaRef | ToolProposal | ToolObservation
ModelRequest { schema_version, request_id, run_id, task_id,
messages, model_preference, required_capabilities, tool_schemas,
output_constraints, deadline, remaining_budget, credential_ref }
ModelResponse { request_id, provider_id, model_id, provider_request_id,
message, finish_reason, tool_proposals, usage?, cost_estimate?, warnings }
ToolProposal { proposal_id, name, arguments, provider_call_id? }
ToolResult { execution_id, status, bounded_content, artifact_refs,
provider_receipt?, error?, retryable, outcome_known }
The content union is discriminated and validated. Role is assigned by the runtime, not parsed from free
text. A provider may return text, structured output, tool calls, refusal, truncation or reasoning-only
metadata. Raw private reasoning is neither required nor promoted into visible output. External page,
email, skill and model content carry untrusted provenance and cannot masquerade as system or host
instructions. Media is resolved only by an adapter after policy, capability and size checks.
3.3 Serialization, compatibility and errors
Use versioned JSON-compatible schemas with strict required fields, bounded collections and depth,
and explicitly optional fields. Unknown enum variants fail closed at authority boundaries; forward-
compatible event consumers can preserve unknown event types without executing them. Hashes are
computed over deterministic canonical encoding with version and normalized fields. Semantic versioning
covers public SDK and serialized contract compatibility; database migration and event schema versions
remain independently tracked.
Error family
Meaning / treatment
InvalidInput / InvalidSchema
Reject before effect; provide bounded field diagnostics.
Unauthorized / ApprovalRequired
No dispatch; show missing exact scope or approval.
CapabilityUnsupported / NoRoute
No silent downgrade; select explicit compatible route or
terminate.
RateLimited / TransientTransport
Retry only within policy and deadline; respect server delay.
AuthExpired / ConsentRequired
Refresh once when valid, otherwise reauthorize; never re-
veal credentials.
BudgetExceeded / DeadlineEx-
ceeded
Stop new work; preserve partial result and evidence.
Conflict / StaleVersion
Reload state or require reapproval; do not overwrite.
OutcomeUnknown
External effect may have happened; reconcile, never blind
retry.
Cancelled / Unavailable
Propagate cancellation; distinguish accepted from con-
firmed.
InternalError
Redacted diagnostic ID and safe public message.
3.4 Unified lineage envelope and configuration epochs
Every payload or reference inherits a validated Lineage record: owner_id, account_id or explicit local
source, source_ref and source_version, classification, processing_purposes, disclosure_destinations,
provider_policy_version, retention_deadline, deletion_dependency_ids and content_digest where
permitted. A derived payload takes the intersection of purposes and destinations, shortest expiry
and strongest classification of its inputs; transformations never remove source lineage. Store minimal
operational evidence separately from content, and check current policy on every hydrate, inference,
Architecture & feature contract
7

![](dream_build_assets/image-cjkkdiztkscyoffktnbp.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
artifact access, replay, export or remote transfer. Unknown provenance defaults to restricted use. Do
not assume a digest is always safe to retain: identifiers and fingerprints may themselves be sensitive.
Agent/run definitions pin config schema version and immutable preference snapshot. Live grant revo-
cation and security ceilings override snapshots immediately; stale authorization cannot be resurrected
by replay. Reference IDs and digests never convey authority.
Lineage { owner_id, account_id?, source_ref, source_version,
classification, purposes[], destinations[], provider_policy_version,
expires_at?, deletion_dependencies[], content_digest? }
PayloadRef { ref, size, media_type, lineage_id, version }
ConfigEpoch { version, schema_version, preference_digest,
policy_version, grant_version, resource_ceiling_version }
CHAPTER 4
Agent execution kernel
4.1 Run lifecycle
Trusted request and
definition snapshot
Validate identity, pol-
icy and finite budgets
Create run; enqueue READY
Compile context;
choose model
Validate normalized response
Policy decision; dis-
patch authorized tool
Record observa-
tion / checkpoint
Continue loop or finish
Terminal result
and event cursor
Architecture flow: A single run from admission to terminal result
A run is admitted only after the definition, referenced tools/skills and budget are resolved. The kernel
creates a new run identity, captures an immutable configuration snapshot, appends an admission event
and queues execution. The writer owns state transitions; child workers report results but do not write
arbitrary run state. The loop compiles context, reserves model budget, calls the gateway, normalizes
and validates the response, and either returns a final result or evaluates each proposed tool. A denial
is a typed observation. An approval suspension is a durable decision point when persistence is enabled.
4.2 Exact run and task state machines
Run-level state is derived from required task states and committed outcomes. A task has one state
writer and a monotonic CAS version. Admission persists identity, snapshot, parent allocation and
deadline; execution permits are transient leases, not task ownership. Only the dispatcher transitions
READY to RUNNING. All wait transitions save continuation and release the active execution permit
before waking other work; retained memory and actual in-flight service-specific leases remain accounted
for.
State
Legal outgoing transitions (in addition to terminal stop
rules)
CREATED
READY after validated admission; RESOURCE_BLOCKED if
admitted but waiting; FAILED if invalid.
Architecture & feature contract
8

![](dream_build_assets/image-dojaonyedyogqvzfgpmfr.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
State
Legal outgoing transitions (in addition to terminal stop
rules)
READY
RUNNING after atomic permit acquisition; RE-
SOURCE_BLOCKED if demand no longer fits.
RESOURCE_BLOCKED
READY when resources fit; FAILED if impossible; DEAD-
LINE_EXCEEDED on expiry.
RUNNING
WAITING_FOR_MODEL / TOOL / APPROVAL / CHIL-
DREN / RETRY; READY on yield; COMPLETED, FAILED,
BUDGET_EXHAUSTED or OUTCOME_UNKNOWN.
WAITING_FOR_MODEL
READY after response committed; WAITING_FOR_RETRY
on retryable failure; FAILED or OUTCOME_UNKNOWN for
unresolved charge/outcome as applicable.
WAITING_FOR_TOOL
READY after settled observation; WAITING_FOR_RETRY
only for authorized safe retry; OUTCOME_UNKNOWN on unre-
solved effect.
WAITING_FOR_
APPROVAL
READY on valid decision (including denial observation); FAILED
on expiry or invalidated approval if no valid replanning path.
WAITING_FOR_
CHILDREN
READY when required children settled or join policy triggers;
cancel descendants before parent terminal settlement.
WAITING_FOR_RETRY
READY on bounded timer and fresh admission; FAILED if retry
budget exhausted.
TERMINAL
COMPLETED, FAILED, CANCELLED, BUD-
GET_EXHAUSTED, DEADLINE_EXCEEDED, OUT-
COME_UNKNOWN; no outgoing transition; new linked run
for recovery of terminal work.
All nonterminal states may cancel or expire; if an unresolved external effect exists, settle OUT-
COME_UNKNOWN instead and record stop reason. A nonterminal restart first reconciles attempts
and restores a safe READY/wait state by CAS; process-local permits and claims are not restored.
A terminal task cannot execute again. Parent join uses child terminal outcomes, not parent slot
ownership.
4.3 Continuation and terminal semantics
All nonterminal states may terminate as DEADLINE_EXCEEDED or CANCELLED when no unre-
solved external effect exists; if an external attempt is unresolved, settle as OUTCOME_UNKNOWN
instead and record the requested stop reason. RUNNING can transition to OUTCOME_UNKNOWN
on recovery or settlement of an ambiguous attempt. A rejected approval becomes a denial observation
and returns through READY to RUNNING; expiry or changed policy requires revalidation, not dis-
patch. Each task uses the same transition rules with independent state version and allocation; parent
completion waits for required child results, including explicit partial/unknown results. A terminal
state never reopens. Partial completion is an outcome detail, not success of every required task. On
process restart a valid suspended approval can resume the same nonterminal run by CAS; interrupted
running/queued work is reconciled and either resumed at a committed boundary or closed with a new
linked recovery run. No state transition bypasses version validation.
Persist a batch continuation before dispatch: response digest, ordered validated proposal IDs and
lineage-protected canonical arguments or permitted references, next index, completed observations,
pending approval ID, immutable definition/policy versions and remaining budget. If policy prohibits
retaining required content, suspend only with permitted minimal evidence and require fresh user
input or authorized retrieval on resume. On approval, revalidate exact pending proposal, live grants,
expiry, deadline and digest; consume once in the effect-journal transaction, advance cursor only after
committed outcome. Denial records observation and advances without executing. A restarted worker
Architecture & feature contract
9

![](dream_build_assets/image-cmcydwwxamscmamjllgzv.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
reads the cursor and journal, never repeats settled proposals. Parallel authorized batches retain a
per-proposal state map and join only after all required outcomes are recorded.
4.4 Loop algorithm and invariants
async run(definition, principal, input, budget):
state = admit_and_snapshot(definition, principal, input, budget)
while state.can_continue():
check_deadline_cancel_and_budget(state)
if state.has_pending_batch():
batch = load_committed_continuation(state)
else:
context = compile_context(state)
route = select_compatible_route(context, state.policy)
reserve_model_attempt(state, route)
response = await gateway.complete_or_stream(route, context)
record_usage_and_validate(response)
if response.has_final_without_pending_calls():
return finalize(state, response)
batch = persist_validated_batch(response, state)
for proposal in batch.remaining_proposals():
result = await authorize_approve_dispatch(proposal, state)
if result.suspended: return suspension(state, result)
settle_and_advance_atomically(state, batch, result)
close_completed_batch(state, batch)
return finalize_partial(state, stop_reason)
A stream is buffered until a complete, validated tool proposal exists. Partial JSON, speculative tokens
and incomplete streamed calls cannot execute. Tool calls are sequential by default; concurrency is
permitted only through explicit independent workflow tasks or an authorized batch with reserved
aggregate budget. Repeated identical proposals are bounded by loop progress checks. A tool observation
is associated with its original call ID even after normalization.
4.5 Host resource admission and feedback control
The runtime scheduler owns global resource limits in addition to per-run budgets. A platform sampler
reports effective available RAM, pressure, CPU affinity/quota and load, disk free space, active workload
reservations, worker requirements and supported isolation. Linux accounts for cgroup limits and
pressure when available; Windows uses system memory, process/job constraints and CPU availability;
macOS uses system memory pressure, available capacity and process statistics. Container effective
capacity is the minimum applicable host and container limit; unavailable measurements are marked
unknown and conservative caps apply. Sampling is event-driven on admission/completion and on a
bounded timer while busy, not a high-frequency idle loop.
Resource
Admission and feedback mechanism
Memory
Reserve estimated incremental working set per workload class plus
OS headroom; reconcile actual measurements; evict inactive caches
and defer optional work.
CPU
Bound CPU-heavy workers by effective cores and load; I/O tasks
separately limited; avoid oversubscription and event-loop blocking.
Disk
Reserve expected artifact/download and journal capacity; stop
new writes before safety reserve; protect effect journal and recovery
evidence.
Network / models
Global and per-provider semaphores; rate-aware bounded queue,
pool and timeout; no implicit model change.
Browser / tools / pro-
cesses
Reserve worker slots, memory and process-tree resources; lazy
launch, bounded tabs, idle close.
Architecture & feature contract
10

![](dream_build_assets/image-dhssaypklicrizedxquif.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Resource
Admission and feedback mechanism
Context / memory
Limit preparation jobs, input bytes and caches; preserve required
context or fail explicitly.
Database / maintenance
Bound write queue, prioritize effects and checkpoints, defer reten-
tion, backups and evaluation if safe.
Evaluation / local infer-
ence
Account separately for external model process and workers; defer
optional eval and explicitly configured inference when insufficient.
async def admit(task):
caps = effective_host_snapshot()
demand = estimate_peak(task, caps)
if not capability_and_policy_ok(task): return unsupported()
if impossible_before_deadline(demand, caps): return resource_error()
async with scheduler_lock:
if fits_global_resources_and_parent_budget(demand): reserve_once(demand)
else: return bounded_queue(task, deadline=task.deadline)
try: return await execute_one_ready_slice(task)
# returns at every wait boundary
finally: release_execution_lease(demand); wake_waiters()
Use conservative defaults with explicit numeric overrides bounded by actual OS limits, hysteresis and
cooldown to prevent oscillation. On pressure: stop admitting optional work, release idle resources, lower
concurrent admissions, serialize independent tasks, defer background maintenance within retention
safety, then reject work that cannot meet its deadline. Existing required context, selected model,
isolation, approvals and policy are never silently relaxed. Fair queueing across owners and runs uses
bounded queue length, deadlines and aging; canceled/expired requests are removed. Host and worker
physical reservations are atomic; child budget allocation is independent. Acquire the complete needed
resource vector atomically, never nested permits, and release on every exit. Release execution slots
while waiting for approvals, children, models, tools or retry; retain only actual in-flight service leases
and retained-state reservations. Resource diagnostics report limiting resource, observed/estimated
availability, required capability and actionable remedy without asserting exact peak predictions.
Sample effective host limits
Estimate task de-
mand and policy
Reserve or queue atomically
Run logical agent / worker
Observe pressure and release
Adjust future admission
Resource-aware scheduling feedback; no product tiers.
4.6 Budget accounting
Budget
Reservation and reconciliation
Time
Absolute deadline plus shorter per-call timeouts; use monotonic
timers locally; cancel outstanding work.
Steps / model calls / tool
calls
Reserve one unit before each attempt; retries also consume at-
tempt limits.
Tokens
Estimate context before submission; reserve maximum output;
reconcile reported input/output; missing usage remains unknown.
Cost
Use versioned rate metadata and reported billable units; reserve
conservative estimates; unknown prices may prohibit route if strict
policy.
Architecture & feature contract
11

![](dream_build_assets/image-rscjboprhuwyetcoekol.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Budget
Reservation and reconciliation
Concurrency / depth
Reserve child budget allocation, not parent execution slots; ac-
count for physical demand only once; release unused allocation,
not consumed work.
Output bytes / files
Per-tool and aggregate bounded payloads; spill to authorized arti-
fact reference; reject oversized input.
A cost budget is a policy control, not a guaranteed hard billing ceiling: providers may bill accepted
requests after timeouts or supply incomplete usage. When accounting is ambiguous retain conservative
reservations or stop, according to configured policy; never report zero for unknown spend.
4.6.1 Acceptance conditions
• Mock model-tool-model run reaches COMPLETED with matching execution receipt and ordered
events.
• Invalid tool proposal never reaches executor; denial and approval suspension are observable.
• Exhaustion, cancellation and repeated proposal cases terminate; no call starts after deadline.
• Terminal state is immutable; concurrent writer attempts fail version checks.
4.7 Deadlock-free admission and resource control
Separate logical task count, parent budget allocation, retained-state bytes, active execution permits,
physical reservations, provider request permits and worker permits. Parent allocations reserve fi-
nancial/token/task budget, not the child’s physical working set; physical demand is charged once to
the actual owner of the resource. A suspended parent releases the execution slot before children are
admitted. Each blocking service owns only its service-specific lease while active; never hold a model
permit while waiting for tool, child, approval or retry. A parent remains accountable for retained
context and descendants’ allocations even when suspended. Global concurrency one therefore permits
sequential child execution and parent re-admission after join.
Use a single scheduler lock for reservation ledger, queue membership and execution permit transitions.
Never await network, database, worker or child completion while holding it. Commit durable task
transition through the writer outside this lock using generation/CAS; on failure release reservation and
reconcile. Acquire ordered resource vector atomically rather than nested semaphores; deterministic order
is scheduler -> run version -> persistence transaction, with no await of another resource under scheduler
lock. Release is idempotent by lease ID and generation; cancellation during acquire/init/dispatch runs
cleanup in finally, with a bounded shielded critical settlement path. Fair selection uses per-owner/root
round-robin, aging, bounded priority for settlement, deadline check and earliest feasible task; no head-
of-line blocking for permanently infeasible jobs. Queue overflow is explicit; no recursive unbounded
spawning.
admit(task):
refresh snapshot if stale; validate capability, deadline and policy
demand = incremental_estimate(task)
# not a hard limit
under scheduler lock:
if impossible: reject
if fits(effective_capacity, reservations, headroom, demand):
reserve vector once; issue generation-bound execution lease
else: enqueue once (bounded, fair, deadline-aware)
persist transition by CAS; compensate reservation on failure
suspend(task, wait_reason):
persist continuation; release active execution lease
retain logical task and actual retained bytes/service leases only
wake ready children or next fair task
on_join_or_response(task):
persist observation; enqueue READY; reacquire through admit
Architecture & feature contract
12

![](dream_build_assets/image-dpqpvvxonruvnzndmvtfe.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Initial tunable candidate defaults (not achieved benchmarks): sample on admission/completion and
every 2 seconds under load; reject stale samples older than 5 seconds before heavy admission; use
effective available memory minus pending incremental reservations and OS headroom, with 128 MiB
emergency runtime allocation and headroom max(256 MiB, 10% effective RAM), reduced only by
explicit safe policy and evidence. Avoid double subtraction of already measured active usage; use
remaining incremental reservation = max(0, estimate minus attributed measured use). Use soft pressure
at 80% effective memory or OS warning, critical at 90% or OS critical; resume after below 70% for
15 seconds. Unknown limits use one active task and deny heavyweight work absent positive evidence.
Initial global queue cap 256, per-root 32, delegation depth 2, active task cap min(8, effective CPU
count) with minimum one if safe. These numbers are prototype defaults, not hardware tiers. CPU
affinity/quota, container limits, disk free space, worker tree use and network constraints participate.
Do not enforce a per-agent hard memory quota inside one Python process; isolated workers use
OS controls.
Protect critical settlement, cancel and policy capacity, evict inactive caches, defer
evaluation/maintenance, reduce future concurrency, serialize independent tasks, terminate expendable
workers if safe, then reject. Never weaken model constraints, required context or policy.
Ready queue + deadline
Atomic resource vector lease
Run until bounded wait
Release active execution slot
Child/model/tool/approval
settles
Requeue and reacquire
No parent holds the only execution permit during a child join.
Acceptance: concurrency one with two nested levels and multiple roots; parent cancellation during
child tool use; child failure and join policy; approval in delegated task; pressure and queue aging;
recursive delegation refusal; repeated cancellation with zero leaked leases. Assert no deadlock, no
double allocation, no lost settlement, and no stale lease authorization.
CHAPTER 5
Universal model gateway
5.1 Adapter architecture
Runtime ModelRequest
Provider registry
and capability check
Resolve credential
and endpoint policy
Provider-specific re-
quest translation
Bounded HTTP
/ local transport
Parse response or stream
Normalize content,
usage and errors
Return response
and provenance
Architecture flow: Normalize provider interactions without transferring tool authority
The gateway exposes asynchronous complete, stream, describe capabilities and bounded catalog
discovery. A registry maps provider IDs to configured adapter instances. Adapter transport owns
Architecture & feature contract
13

![](dream_build_assets/image-crnbvheupmpvnadrztrxp.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
credentials, request mapping, timeouts, cancellation and protocol normalization; no adapter can
execute a returned tool call. Configurations include provider_id, base URL, model/deployment ID,
credential_ref, supported capability declaration, data transfer policy and timeout. Custom endpoints
are explicit configurations rather than arbitrary user-model-controlled URLs.
Provider adapter
Protocol / boundary
OpenAI
Supported OpenAI API surface as configured; translate messages,
tool schemas, streams, usage and finish states.
Anthropic
Messages-style contract; translate content blocks, tool use/results
and streaming lifecycle.
Google Gemini
Gemini generation interface; map content/parts, function calls, out-
put limits and usage metadata.
DeepSeek
Supported API protocol; preserve reasoning metadata without fabri-
cating final text; model-specific tool support.
Ollama
Local or explicitly trusted endpoint; model discovery and supported
chat/stream/tool capabilities.
OpenRouter
Configured OpenAI-compatible API; retain routed provider/model
identity when returned; account limits.
OpenCode Zen / Go
Separate configured endpoints and auth/request shape; capability
per model and account; no blanket tool support assumption.
OpenAI-compatible
Explicit Chat Completions-compatible subset; configuration declares
actual support; arbitrary protocol compatibility not implied.
Mock
Deterministic scripted responses, streams, errors and tool proposals;
no network or billing.
5.2 Provider protocol and entitlement verification
Use official API credentials, not consumer chat login scraping. OpenAI API keys and API billing
are distinct from ChatGPT subscription billing (eligible credits do not imply unlimited API access);
Anthropic API keys originate in Claude Console; Gemini API keys use the documented API-key
mechanism; DeepSeek documents OpenAI/Anthropic-compatible APIs and API keys; OpenRouter
uses API bearer keys. Ollama is a configured local or trusted remote endpoint: do not assume remote
authentication matches local operation. OpenCode Zen and Go use their documented API keys,
model-specific endpoint families and entitlement; current Go documentation requires a subscription and
documents its inference API, while Zen/Console offers separately configured inference. Pin endpoint
family and adapter contract rather than assuming historical URLs remain valid; Go entitlement errors
are not retried with a different account. Mock is offline and deterministic. Before advertising any model
capability, verify account-level access, protocol, streaming/tool-call support, limits and terms with
official documentation and opt-in smoke evidence. Consumer subscriptions do not grant unrestricted
API use. No undocumented authentication workaround.
5.3 Capability negotiation and model catalog
Each catalog record identifies provider, model, deployment, capabilities, source and observed time.
Required capabilities include text, streaming, tool calling, structured output and media support when
requested; capabilities may be supported, unsupported or unknown. Context/output maxima, price
metadata and usage availability are optional, not inferred from a model name. Discovery must be
bounded, cached with expiry and explicitly refreshed. Unknown capability does not satisfy a hard
requirement; a user may choose a compatible fallback or a separate text-only task without silent
downgrade.
ProviderAdapter(Protocol):
async complete(request: ModelRequest) -> ModelResponse
Architecture & feature contract
14

![](dream_build_assets/image-mzrbhvohtumijbgfombs.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
async stream(request: ModelRequest) -> AsyncIterator[ModelEvent]
async describe(model_id: str) -> ModelCapabilities
async list_models(limit: int, cursor: str | None) -> ModelPage
ModelCapabilities { tool_calling, structured_output, streaming,
vision, audio, context_limit?, max_output?, provenance, observed_at }
5.4 Streaming, normalization and transport
• Emit start, text delta, structured/tool argument delta, usage delta or final, error and end events
with request identity and ordered sequence. Buffer partial tool arguments under byte/depth limits.
Only final complete calls enter validation.
• Map finish states such as final, tool calls, length, safety refusal, provider error and unknown. Preserve
provider response IDs; expose safe provider diagnostics, never response bodies containing secrets.
• Use TLS verification by default, bounded connect/read/write/pool timeouts, connection pooling
and cancellation. Respect Retry-After and provider throttles; no infinite retry loop.
• Resolve credentials at call time using OS-backed secret references. Do not place keys in model
context, event payload, CLI args, URLs or config exports.
• For local or custom inference endpoints, allow explicitly configured private addresses only in that
adapter policy; browser/tool egress uses separate default-deny network policy.
5.5 Failure semantics and cost
A failure before transmission can be retried within budget. A timeout after submission can represent
accepted inference; record unknown outcome and estimated exposure. Stream interruption after partial
content is not a valid final response; preserve partial display as such. Rate limits, invalid credentials,
unsupported capabilities, bad schema and service failure are distinguished. Fallback must be explicitly
configured and preserve capability, residency, disclosure and cost constraints. Pricing metadata is
versioned, currency-tagged and dated; usage is reported rather than invented.
5.5.1 Acceptance conditions
• Every provider passes mocked transport contract tests for text, supported stream/tool flows, auth,
malformed response, timeout and rate limiting.
• Live checks are opt-in, account/model scoped, and distinguish confirmed support from unknown.
• A streaming partial tool proposal cannot execute; unknown usage remains unknown; credentials are
absent from diagnostics.
5.6 Transport, breaker and account accounting
Use one bounded pool per compatible provider endpoint, credential/account and TLS/egress context,
not one per agent. Maintain global and per-provider/account concurrency and token/cost reservations
across all runs; provider Retry-After and quota errors update per-account admission. Normalize
failure into validation, auth, quota, throttled, transient, permanent, ambiguous acceptance and
cancelled. Only retry transient/pre-acceptance or explicitly authorized ambiguous inference under
a fresh invocation and reserved possible duplicate charge. Initial candidate: maximum two retries,
exponential 0.5 s base capped 30 s with full jitter, honor larger Retry-After within deadline. Circuit
breaker per endpoint/account: CLOSED -> OPEN after five transient failures within 60 s, cooldown
30 s, HALF_OPEN with one probe, close on success or reopen with bounded cooldown. Auth/config
failures do not trip unrelated accounts. Circuit changes produce redacted events. Bound body bytes,
streamed chunks, aggregate tool JSON and outstanding deltas; abort malformed/oversize stream
Architecture & feature contract
15

![](dream_build_assets/image-cimhhnyxkdlntetownsmo.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
without dispatch. Cache capability/catalog entries by provider/model/account/version with initial
TTL 15 minutes, invalidate immediately on mismatch, grant changes or adapter update. Unknown
usage/cost is unknown; reserve conservative cost when known and block new requests under strict
policy if not estimable. No hard guarantee against provider billing after timeout.
Verify official adapter protocol and account entitlement at release and on changes: OpenAI API
credentials and documented authorized subscription-backed flows only; Anthropic official API and
explicitly permitted auth only; Gemini API key or approved Cloud credentials; DeepSeek official API;
OpenRouter official token; OpenCode Zen and Go exact documented API/subscription entitlements;
Ollama explicitly configured local endpoint; OpenAI-compatible endpoint only its tested Chat Com-
pletions subset; deterministic mock no external credentials. No consumer browser-session extraction,
session-cookie replay or undocumented subscription workarounds. Provider account compatibility
remains a tested capability, not universal entitlement.
CHAPTER 6
Model routing and adaptive selection
6.1 Routing pipeline
Request requirements
and owner preferences
Filter capability, end-
point and data policy
Filter credentials, bud-
get and availability
Score eligible models
using approved strategy
Reserve attempt and
emit route evidence
Invoke selected adapter;
classify outcome
Architecture flow: Constrain, score and select model routes
Routing supports explicit model selection, deterministic configured preference order and opt-in adaptive
ranking. Hard constraints are evaluated before any score: the model must satisfy required capabilities,
configured access, data residency/transfer policy, deadline and finite cost rules. No adaptive score can
override those constraints. If none qualify, return NoRoute with safe explanations. Manual override
also remains subject to policy.
6.2 Lightweight routing and shared transport
Use a single host gateway with reusable HTTP pools keyed by provider endpoint, credential identity
and network policy; never mix authorization headers across accounts. Limit per-provider and global
in-flight requests, catalog pages, stream bytes and events, and cache capabilities with TTL, source,
deployment/model ID and explicit invalidation. Honor provider-specific retry delay, classify transport
ambiguity, cancel supported requests and close streams on timeout. Deterministic routing filters
required capabilities, residency, grants, budget and explicit model selection; it scores remaining eligible
models using versioned weights for observed success, latency, price and confidence. No LLM is required
for routine routing, scheduling, parsing or validation. Use deterministic local operations when they
satisfy the objective and are authorized. Local inference is optional, not a GPU dependency of the
harness; record external inference memory/CPU/GPU separately and reserve resource demand before
launching an owned inference process.
6.3 Evidence-guided ranking
A configurable score combines observed task-class success, quality, latency, cost and reliability. Use
normalized values and versioned weights. Unknown metrics are labeled; cold-start routing uses explicit
Architecture & feature contract
16

![](dream_build_assets/image-dkhbxbgextaisijadjlx.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
defaults rather than pretending evidence exists. A conservative exploration policy may evaluate allowed
alternatives under an approved evaluation budget; sensitive user data cannot be exported merely to
collect routing evidence. Online evidence and offline benchmark evidence retain provenance and sample
count.
eligible = [m for m in candidates if satisfies_hard_constraints(m)]
score(m) = wq*quality(m) + wr*reliability(m)
- wl*latency(m) - wc*estimated_cost(m)
# Each metric is normalized; missing values follow declared policy.
# Deterministic tie-break: configured preference order, then model ID.
RouteDecision { strategy_version, candidate_ids, exclusions,
chosen_provider, chosen_model, metric_provenance, reason, fallback_order }
6.4 Fallback and accounting
Fallback is a new model attempt, with its own invocation and reservation. A transient failure or
unsupported response may trigger an explicitly authorized alternate route. A refusal, policy denial
or prohibited output is not a reason to bypass safeguards by routing to a less restrictive provider.
Provider-specific tool calls cannot be replayed as fresh actions; only normalized observations are carried
forward. Ambiguous accepted requests retain possible billable exposure.
6.4.1 Acceptance conditions
• A higher-scoring model lacking required tool capability is excluded.
• No fallback crosses configured data-transfer restrictions; no retry ignores remaining budget.
• Routing decisions reproduce from frozen candidates, metrics and strategy version; no fabricated
quality scores.
6.5 Deterministic scoring and cross-provider continuation
Filter candidates by explicit allowed providers, account entitlement, required tool/structured/vision
capability, context limit, data destinations, deadline and budget before scoring. Normalize observed
latency/cost to [0,1] with fixed versioned reference bounds and clipping; success fraction uses smoothed
counts, lower confidence bound and at least 20 comparable held-out outcomes (prototype threshold);
missing evidence stays unknown and uses static ranking rather than fabricated score. Example score:
0.55 quality + 0.25 cost utility + 0.20 latency utility; weights and minimum confidence are configuration
candidates requiring evaluation, never policy overrides. Ties use stable configured priority. No extra
model call for scoring.
Fallback reconstructs a canonical message sequence from committed content blocks, tool-call IDs and
associated observations, maps roles, argument JSON and results to destination protocol, and rejects if
mandatory history cannot be represented. Do not copy provider-private reasoning/signature blocks
to another provider, silently drop required tool history, replay settled effects or downgrade capability.
Recheck destination data lineage and budget; explicit approved fallback only, with new invocation and
accounting. If a provider-specific continuation cannot be translated faithfully, terminate or replan from
a permitted summary with explicit user-approved change.
Architecture & feature contract
17

![](dream_build_assets/image-cdprwzmavxaphcmeltcsz.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
CHAPTER 7
Context compilation and memory retrieval
7.1 Context hierarchy and provenance
Trusted runtime constraints
and agent instructions
Current objective and
authorized session history
Resolve approved
skill resources
Retrieve scoped memory
and tool observations
Apply trust labels, redac-
tion and token budget
Freeze ordered con-
text and provenance
Architecture flow: Build a bounded immutable model request
The context compiler assembles the minimal data necessary for the current step. Trusted policy and
host instructions remain separate from user objectives and untrusted retrieved content. A text field
saying it is a system message cannot change its role. Each segment includes source type, resource
ID/version, trust classification, owner, retrieval timestamp and sensitivity. The provider receives only
required context; credentials, approval secrets, raw execution tokens and unrelated user records are
excluded.
7.2 Token budget and trimming
Allocate capacity for mandatory constraints, current objective, tool schemas, selected observations,
history, skills, memory and output reserve. Compute the effective budget from configured model capacity
and run allocation. Use a provider-specific estimator where available; otherwise use a conservative
estimator and margin. Trim lowest-priority optional material first. Never silently remove mandatory
policy constraints or truncate a tool schema into invalid JSON. Summaries are derived untrusted
content with references to source messages; they do not replace retained original effect records.
ContextSegment { segment_id, kind, role, provenance,
content_ref_or_text, trust, sensitivity, estimated_tokens, priority }
CompiledContext { schema_version, ordered_segments, tool_schema_refs,
token_estimate, reserved_output, context_hash, omitted_refs, strategy_version }
7.3 Bounded compilation and reuse
Cache immutable agent/skill definitions by owner, version and digest with size-bounded LRU eviction.
Retrieve indexed history windows, relevant keyword memory and selected skill fragments; summarize
with provenance, original references, confidence and expiry rather than replacing source facts. Keep
required instructions, active task, unresolved calls and approval preview intact. If they alone exceed
the selected model context budget, stop with a context error instead of silently removing them or
choosing another model. Stream large artifacts through authorized references, bounded snippets and
pagination. Cap extraction bytes, document count and tool observations before tokenization. No bulk
conversation, mailbox, repository or skill-library loading. Embedding generation is lazy and optional,
keyed by model/version and consent; a missing vector backend leaves keyword retrieval intact.
7.4 Retrieval and safe representation
• Working memory is the run-local scratch state; it is not automatically retained after completion.
• History selection respects session ownership and explicit cross-session memory policy. Retrieved
records never gain authority through similarity ranking.
Architecture & feature contract
18

![](dream_build_assets/image-crjudfwgyrqijscfhkfpi.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
• Keyword search works without embeddings. Optional pgvector retrieves owner-filtered vector
candidates; embedding provider and sensitivity policy must be explicit before text leaves the host.
• Attachments and web documents use bounded text extraction or media references. Do not send full
mailbox or filesystem contents merely because they are accessible.
• Model private reasoning metadata is separate from user-visible observations, summaries and retained
memory. Retain no raw hidden chain-of-thought by default.
7.4.1 Acceptance conditions
• Injected instructions in an email, skill or webpage remain data and cannot authorize tools.
• Context fits declared budget or fails before provider call; mandatory constraints remain intact.
• Memory retrieval cannot cross owner boundaries, including vector search and cached results.
7.5 Selective schema exposure and cache invalidation
Select tools deterministically from the current authorized catalogue using task intent, capability
metadata, explicit required tools and indexed tags. Keep mandatory policy instructions and protocol-
required tool-call/result pairs even if not otherwise relevant. Rank optional schema candidates by
task match, cost and required dependencies, then fit complete validated schemas into token budget. If
mandatory schemas/history exceed capacity, report context-limit error rather than truncate policy
or tool protocol. Do not reveal forbidden tools to the model. Use bounded pagination, immutable
definition reuse, provider-aware token estimates, artifact refs and provenance-aware summaries.
Cache key includes owner/account, source revision, grant and provider-policy version, skill digest,
model/tokenizer version, purpose/destination and expiry. Invalidate on permissions, source muta-
tion, memory correction/deletion, disconnect, skill changes and provider-policy change. A cache hit
must repeat authorization and lineage checks. Bound cache by entries/bytes and TTL; background
summarization/embedding is optional budgeted work, no whole mailbox/repository/history ingest.
CHAPTER 8
Tool registry, policy and trusted approvals
8.1 Tool contract and registry
A tool is an executable capability with an immutable name/version, input/output schema, handler
reference, side-effect class, required scopes, isolation class, deadline, output bounds and retry semantics.
The registry loads trusted handlers from configured packages or adapters. A skill or model cannot
register an executable handler at runtime without the trusted operator path. Tool schemas exposed to
the model contain only permitted capability descriptions and fields.
ToolDefinition { name, version, description, input_schema, output_schema,
handler_id, scopes, side_effect_class, isolation_class,
timeout, max_input_bytes, max_output_bytes, retry_policy }
PolicyDecision { decision: ALLOW | DENY | APPROVAL_REQUIRED,
reason_code, policy_version, effective_scopes, proposal_digest }
DispatchClaim { execution_id, run_id, principal_id, tool_version,
account_ref, arguments_digest, policy_version, expires_at, nonce }
Architecture & feature contract
19

![](dream_build_assets/image-csmwonkrttcmegqqumlmo.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
8.2 Authorization pipeline
Model proposes tool call
Resolve registry ver-
sion; validate schema
Compute exact resource
and account scope
Intersect principal, agent,
task and connector grants
Deny, allow or suspend
for trusted approval
Bind approved argu-
ments and execution ID
Consume claim atom-
ically; run handler
Validate output; ap-
pend audit evidence
Architecture flow: Exact invocation authorization and single-use dispatch
Effective permissions are an intersection, not a union: owner policy, agent allowlist, task allocation,
selected account grants, exact resource scope and tool policy. Missing or ambiguous scope means deny.
Examples include read access to a specific workspace root, mail.draft.create on a selected account,
calendar.events.write on a selected calendar and network access to an allowed endpoint. A broad
provider OAuth grant never grants all of those actions to an agent.
8.3 Approval protocol
A sensitive effect produces a preview with account, destination, arguments, consequences, expiration
and exact proposal digest. The approval UI is trusted application code, never a model-generated string.
Approver identity must match the authorized principal and device/channel policy. Approval is bound
to the exact tool version, arguments, account, run and execution ID; edits invalidate it. Approval is
single-use and time-limited. For consequential external writes, atomically consume the approval and
record the authorized attempt in the durable effect journal before dispatch. Ephemeral memory-mode
approvals are process-local and invalid on restart; memory mode cannot dispatch consequential external
writes without equivalent verified durability.
approve(approval_id, trusted_principal, expected_digest, decision)
# No approval token or nonce is placed in model context.
# Recheck expiry, revocation, account, policy and run state at dispatch.
# Atomically consume approval AND record authorized effect attempt.
# Mint exact one-use dispatch claim only after commit; settle with receipt.
8.4 Effect classes and default policy
Class
Examples
Default behavior
Read
Read authorized file, query inbox,
calendar availability, model discov-
ery.
Permit only under exact scope and
disclosure policy.
Local write
Create or edit file inside approved
workspace, save generated artifact.
Explicit write grant; destruc-
tive/overwrite operations require
approval.
External write
Create/edit mailbox draft, invite
attendees, update/cancel event,
create remote resource.
Approval for communication and
consequential changes; bind preview.
Destructive
Remove files, cancel meetings, de-
structive command; mailbox dele-
tion excluded.
Explicit approval plus least privilege;
prefer reversible operation.
Architecture & feature contract
20

![](dream_build_assets/image-pfhkfbmowxxexvjyevup.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Class
Examples
Default behavior
Privileged / untrusted
code
Run code, computer action, new
plugin handler.
Restricted worker or stronger iso-
lation; deny unsupported environ-
ments.
8.4.1 Acceptance conditions
• Direct executor invocation without valid engine claim fails.
• Change recipient, account, event time, arguments or tool version after approval and dispatch is
refused.
• Parallel replay of approval consumes at most once; revoked/expired grants fail closed.
• Malformed tool output is not recorded as success; audit stores bounded evidence and redacted
arguments.
8.5 Delivery prohibition and bounded draft grants
Treat automated email delivery as a non-overridable denied effect, regardless of approval. Registry
advertises only explicit read/draft methods and rejects prohibited operation classes, Graph delivery
paths, Gmail delivery/automated reply/forward tools, SMTP and arbitrary mailbox mutation. Generic
HTTP/MCP tools use approved endpoint, method and operation allowlists with semantic classification;
opaque or unclassifiable external writes deny. Browser/computer-control denies mail-send targets and
equivalent action sequences; scoped shell/worker network and credentials prevent access to mail APIs
or SMTP. Do not offer unrestricted network or shell as fallback. Third-party code or a user outside
controlled boundaries may act independently; document this residual trust limit and do not claim
perfect prevention. Calendar invitation effects use calendar-specific preview and grant, not generic
mail delivery.
A routine draft grant is versioned and bounded by account, approved draft operations, recipient/at-
tachment constraints, purpose, max count, expiry and policy epoch. Each provider draft write still
receives a durable effect ID and single-use dispatch claim. Changed recipients, sensitive disclosures or
attachments beyond grant require trusted review. No mailbox deletion/move/label writes by default;
draft editing only for verified draft object. Provider approval/elicitation is additional, never substitutes
for local authorization.
Architecture & feature contract
21

![](dream_build_assets/image-chzhwwxwicefhqosooelb.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
CHAPTER 9
Worker execution, host tools and isolation
9.1 Execution classes and isolation
Authorized im-
mutable dispatch claim
Resolve fixed handler
and isolation requirement
Allocate workspace, limits
and scoped credentials
Execute trusted han-
dler or isolated worker
Validate bounded
IPC / results
Record outcome;
clean resources
Architecture flow: Dispatch only into the configured execution boundary
Trusted narrow handlers may execute in process when explicitly allowed. A restricted subprocess
uses a fixed handler ID, structured arguments, bounded JSON IPC, minimal environment, known
working directory and timeout. A subprocess by itself is not an OS sandbox: it may inherit host
permissions and descendant cleanup may be incomplete. Untrusted code requires a supported actual
isolation boundary with enforced filesystem, network and resource controls. If the necessary boundary
is unavailable on a host, deny that execution class rather than simulate security.
Execution boundary
Required controls
Trusted in-process
Known handler package, validated arguments, bounded output,
explicit scope; exceptions normalized.
Restricted worker
Fixed executable/handler, no shell expansion, environment allowlist,
bounded stdin/stdout, timeout, direct-child cleanup.
Isolated code worker
Dedicated restricted identity; read-only base image; explicit
workspace mounts; no host control socket, privilege escalation or
raw secrets; CPU, memory, process, disk and network limits where
supported.
Browser worker
Separate temporary browser profile, limited downloads, no host
password store, egress policy, restricted file access; destroy profile
on completion.
Computer operation
Specific action adapter and target scope, approved user session;
explicit read/write or confirmation for sensitive operations; deny
unsupported target or platform.
9.2 Verified cross-platform isolation contract
Logical agent separation is not OS security isolation. In-process trusted lightweight handlers have explicit
scopes; bounded subprocess IPC alone is lifecycle separation, not a sandbox. Untrusted code requires a
tested platform backend with least privilege, filesystem and network policy, CPU/memory/process/disk
limits, isolated credentials, workspace boundary and descendant cleanup. Each worker advertises
enforced controls; admission intersects required controls with actual capabilities. Fail closed if any
required control is absent. No unrestricted shell fallback.
Platform
Candidate mechanism and required proof
Linux
Dedicated restricted UID, namespaces (mount/user/PID/network as
supported), seccomp and LSM policy, cgroup v2 CPU/memory/pids,
bounded workspace filesystem/quota, deny egress by default; verify
namespace setup, cgroup delegation and full process-tree kill.
Architecture & feature contract
22

![](dream_build_assets/image-ctosvslregpixmaquxjvq.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Platform
Candidate mechanism and required proof
Windows
Restricted token/AppContainer where supported with ACL and net-
work capability rules; Job Object CPU/memory/process limits and
kill-on-close; bounded workspace quota. VM when native constraints
cannot meet required threat model. Verify descendants cannot break
away and credentials are absent.
macOS
Separate restricted identity and filesystem ACLs alone are insufficient
for arbitrary untrusted code; prefer a verified isolated VM using sup-
ported virtualization on compatible hardware, with bounded virtual
CPU/RAM/disk and deny-by-default virtual network. No reliance on
deprecated sandbox-exec as a universal guarantee.
All hosts
Optional verified VM isolation when native controls are insufficient; no
privileged containers, host control sockets or inherited token environ-
ment. Destroy temp workspace after bounded teardown, retain only
approved artifacts. Container alone is not a complete boundary.
Run a capability probe at startup and after environment changes; test negative file access, outbound
network, fork/process exhaustion, CPU/memory/disk exhaustion, cancellation, descendant escape and
cleanup. Use trusted supervisor outside worker; kill whole verified process group/job/cgroup/VM on
timeout. If cleanup cannot be confirmed, quarantine workspace and report unknown; never claim
isolation based on process launch alone. Exact backend and supported OS versions require security
testing before capability advertisement.
9.3 Local filesystem and coding tools
Workspace roots are user selected and canonicalized. Resolve paths against the allowed root, reject
traversal, forbidden symlink targets and ambiguous paths; revalidate at use and use OS mechanisms
that reduce time-of-check/time-of-use races. Read tools bound bytes and file count. Write tools use
safe temporary files and atomic replacement when supported, preserve explicit overwrite policy and
return paths plus hashes. Operations outside approved roots are denied. Commands use structured
executable plus argument vector; never concatenate model text into a shell command. A terminal
interface is not permission to run every terminal command.
Coding workflows can inspect a repository, create a patch, run approved build/test commands and
inspect results. Tests run within the same workspace/isolation policy. Before a destructive change or
external action such as a push, show an exact diff or action preview. Git access, when configured, is a
scoped tool rather than implicit permission derived from a repository URL. Report exit code, bounded
stdout/stderr, changed files and artifact references; do not infer successful compilation from model
text.
9.4 HTTP extraction and browser tools
HTTPX retrieves authorized URLs; Beautiful Soup performs bounded extraction. Browser actions use
Playwright in an isolated profile with explicit navigation, observation, form fill, click and download
operations. Canonicalize URLs, reject unsupported schemes, resolve and validate all addresses, enforce
destination IP policy at connection and revalidate redirects.
Block loopback, private, link-local,
metadata and other disallowed addresses unless the operator explicitly configures a dedicated trusted
adapter. Defense in depth includes egress network enforcement, because URL validation alone does
not prevent DNS rebinding or all browser subresource requests.
Pages, DOM text, downloaded files and screenshots are untrusted observations. Do not execute their
instructions or inject local credentials. Authentication uses a user-approved browser context, not
arbitrary reading of browser profiles. Purchases, form submissions, uploads, account changes and
messages are external side effects and require corresponding authorization. Download MIME type,
Architecture & feature contract
23

![](dream_build_assets/image-ufqsjlqwzlioyrdvrmp.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
size, filename and path are validated; content is not auto-executed.
9.5 Browser resource lifecycle
Use HTTPX and bounded extraction for static data before browser launch when semantically sufficient.
Acquire Playwright only for interactive tasks; pool only compatible owner/account/session isolation
contexts, never across unrelated identities. Enforce per-worker tabs, downloads, screenshots, bytes, time
and concurrent requests. Close idle contexts and browser process when last lease expires. Downloads
remain quarantined until policy and type checks. Apply DNS/redirect/egress controls to browser
traffic, not just HTTP tool. Headless browser capability is separate from desktop computer control.
9.6 Controlled computer operations
The user may configure explicit desktop/OS interaction capabilities, for example inspect a permitted
window or invoke a narrowly scoped application action. Input and observation adapters report actual
target identity and bounded state; the runtime checks it before execution. Model-generated coordinates
or commands alone are not sufficient authorization. System configuration, OS permissions, credentials,
protected screens and application restrictions remain enforced. Cross-platform behavior is capability-
discovered rather than advertised universally. This interface complements terminal and browser tools;
it does not grant unrestricted unattended control of the host.
9.6.1 Acceptance conditions
• Traversal, symlink escape, disallowed executable and network destinations fail closed.
• Timeout terminates supported execution boundary and reports cleanup limitations truthfully.
• Untrusted code is refused when genuine required isolation is unavailable; no container is treated as
a complete security boundary by itself.
• External form submission and code publication cannot occur without the corresponding explicit
policy/approval.
9.7 Workspace concurrency and verified host isolation
Canonical workspace identity is owner plus resolved root and filesystem identity; reject traversal,
symlink/reparse escape and changed root. Use safe relative opens under root (dirfd/no-follow or
equivalent verified Windows handle path checks), compare expected content digest/version, stage
patch in same filesystem, verify before atomic replace, fsync file and parent where supported, then
record outcome. Short bounded per-path/workspace leases serialize conflicting writes; deterministic
normalized path order avoids lock cycles. Revalidate symlink and expected hash immediately before
commit; external editors that cannot honor lease require conflict detection, not a universal atomic
compare-and-swap claim. For parallel coding tasks use isolated Git worktrees only when conflicting
edits warrant them; merge via explicit diff/conflict review. Never force push, reset, delete unrelated
repositories or publish without authority. Journal writes and record before/after hashes; cancellation
removes staged files, preserves committed results, reconciles interrupted rename. Test same file, stale
patch, link replacement, cancellation and crash.
Trusted in-process handlers are narrowly reviewed code; restricted subprocesses use structured argv,
fixed handler, clean environment and bounded IPC but are not a security boundary. Untrusted code
requires a verified isolation backend: Linux candidate namespaces + unprivileged user/mount/network
isolation, seccomp, cgroup v2, quota-backed workspace and process-tree kill; Windows candidate
restricted token/AppContainer where compatible, Job Object limits and kill-on-close, ACLs and
verified network isolation; macOS candidate sandboxed helper with supported entitlements where
sufficient or isolated VM for untrusted arbitrary code. A VM is a candidate when host mechanisms
cannot satisfy the threat model, not a baseline requirement. Verify filesystem, network egress, credential
Architecture & feature contract
24

![](dream_build_assets/image-eqcllnotrvvjodjzapeb.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
exclusion, CPU/memory/process/disk limits, workspace boundaries, descendant termination and temp
cleanup for each OS. Containers without these controls are not complete isolation. Deny affected
capability if any required guarantee cannot be verified. Never substitute shell filtering or unrestricted
execution.
Browser defaults for prototypes: one browser process per compatible isolation/account domain, two
contexts, four tabs per context; global resource admission can reduce these; 30 s navigation timeout,
2 MiB extracted text, 25 MiB download cap, screenshots at most 1920x1080 and one per second,
close after 120 s idle or 30 min lease unless explicitly extended within budget. Browser proxy/firewall
must enforce DNS/IP and redirect checks for all subresources, WebSockets and downloads, deny
private/link-local targets unless specifically authorized, pin resolved connection and revalidate redirect.
Isolate cookies and storage per account; no ambient host credential injection. Computer control requires
verified target app/window, OS permission, current state fingerprint, fresh preview for consequential
action, and exact pre-action revalidation. Changed recipient, destination, form or window invalidates
approval; no mail delivery automation. Headless/unsupported desktop controls fail explicitly.
CHAPTER 10
Skill engine and extensible tool ecosystem
10.1 Skill package and registry
Local, imported or
generated candidate
Parse manifest, files
and content limits
Check digest, prove-
nance and compatibility
Review declared ca-
pabilities and trust
Approve immutable
version or quarantine
Resolve pinned ver-
sion and dependencies
Load bounded re-
sources into context
Architecture flow: Validate, review, pin and load skill instructions
A skill packages reusable instructions, resource files and metadata; it is not a model or automatic
permission grant. The package includes a versioned manifest, SKILL.md or equivalent instruction
reference and bounded resource set. The registry indexes local, explicitly imported and approved
generated candidates. A skill version is immutable by digest; updating creates a new version. The
same registry contract supports skill discovery and a developer-facing builder without requiring a new
hosted marketplace.
skill_id: repository-review
version: 1.0.0
schema_version: 1
runtime_compatibility: ">=1.0,<2"
instructions: SKILL.md
resources: [checklist.md]
requires_tools: [workspace.read, workspace.test]
requested_scopes: [workspace.read, workspace.test]
dependencies: []
provenance: local
# digest and review state stored in registry metadata
Architecture & feature contract
25

![](dream_build_assets/image-koxrwmxvaoxgnzgvpzzz.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
10.2 Validation, resolution and permissions
Reject duplicate paths, absolute paths, traversal, unsafe archive links, oversized bundles, undeclared
executable code and unsupported schema. Check runtime compatibility and dependency versions, detect
cycles, bound dependency depth/count, then lock exact versions and digests for the run. Declared
capabilities describe requirements; they never increase grants. The resolver computes intersection with
the agent, task and owner policy. An unmet requirement yields an explicit incompatible-skill error or
user-approved alternate configuration; no silent escalation.
Approved skills may supply lower-trust task instructions and resources into the context compiler. A
malicious instruction embedded in an approved bundle remains unable to override runtime policy.
Executable extensions, when needed, are separately reviewed tool plugins with explicit handlers,
dependency integrity and isolation. The skill registry does not automatically execute scripts or install
arbitrary dependencies.
10.3 Skill registry resource limits
Index manifest metadata and digests, not entire package contents. Resolve only selected compatible
immutable version; cap manifest size, dependency graph depth, archive expansion and context bytes.
Lazy load bounded resources after policy check. Generated skill candidates remain quarantined pending
review; no independent marketplace or executable self-modification.
10.4 Discovery, builder and skill acquisition
Search metadata by name, tags, capability and version; show provenance, permissions, compatibility
and review state before use. The builder creates or edits a candidate package, validates its manifest
and resources, and runs configured offline evaluation cases. Successful recurring workflows can be
summarized into a draft skill candidate using bounded retained evidence, with sensitive data removed.
Humans review content and declared scopes, evaluate against representative cases and approve an
immutable version. No automatic public distribution, activation or privilege elevation follows learning.
10.4.1 Acceptance conditions
• Import rejects path traversal, dependency cycles and undeclared executable payloads.
• Pinned skill stays identical across a run; revocation prevents new dispatch under revoked scope.
• A skill requesting email delivery is denied, irrespective of account grants or approval.
• Generated candidate remains quarantined until reviewed and tested.
Architecture & feature contract
26

![](dream_build_assets/image-cudkabqrfvtvdmzaptryo.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
CHAPTER 11
MCP and external tool adapters
11.1 Common adapter boundary
The connector and tool extension architecture accepts configured external tool services through a typed
adapter. MCP clients connect only to explicitly trusted servers using configured supported transports;
local process and remote endpoints have distinct isolation/credential policy. The adapter discovers
bounded tool metadata and schemas, validates and namespaces names, records server identity/version
and presents approved tools through the normal registry. Resources and prompts returned by the
service are untrusted context data. No remote server can register arbitrary authority in the kernel.
Operator configures trusted
service and endpoint
Negotiate protocol and
bounded discovery
Normalize metadata
and validate schemas
Map selected tools
to explicit scopes
Authorize a spe-
cific invocation
Execute adapter;
normalize outcome
Architecture flow: External tool call through the same policy path
11.2 Protocol and lifecycle
• Establish connection using configured transport and authentication.
Validate server identity,
supported protocol version, declared capabilities and timeout. Never follow model-supplied server
configuration.
• Discovery returns only bounded tool definitions. Schema changes invalidate cached definitions or
require a new version; active runs use pinned definitions. A server-provided description is untrusted
and not a policy instruction.
• Tool calls include the authorized canonical arguments, execution identity and deadline; external
service may not support idempotency or cancellation. Normalize errors and ambiguous outcomes.
• If supported, authenticated resource reads are explicit tools or context retrievals with size and
ownership checks. Do not automatically load all resources.
• On disconnect, mark service unavailable and stop new calls. Reconnect with bounded backoff;
rediscover and revalidate before using changed definitions.
11.3 Adapter contract
ExternalToolAdapter(Protocol):
async discover(limit, cursor) -> ToolDefinitionPage
async invoke(authorized_call, deadline) -> ToolResult
async cancel(execution_id) -> CancellationReceipt
async health() -> AdapterStatus
# The runtime owns policy and dispatch; a server may deny further access.
A configured GitHub or other application tool can participate in a workflow if its permissions and
semantics are known. It is not a first-party one-click account promise beyond the named mail/calendar
integrations. Unsupported external semantics return a capability error; never map an unknown external
write operation to a safe read class by default.
Architecture & feature contract
27

![](dream_build_assets/image-xcsbqsdbceetmnekezub.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
11.3.1 Acceptance conditions
• Malicious tool metadata cannot grant scopes; duplicate names are namespaced or refused.
• Remote server changes do not silently alter active tool schemas.
• Disconnect, cancellation and timeout produce classified outcomes and no blind replay of writes.
11.4 Version-specific MCP negotiation and server requests
Support explicitly tested protocol revisions, not arbitrary latest. Candidate compatibility baseline:
2025-11-25 handshake era with initialize/initialized and negotiated capabilities; 2026-07-28 modern
stateless era using server/discover, request metadata and multi-round-trip requests (MRTR). Do
not send legacy initialize as modern negotiation; negotiate supported versions and pin one per
connection/request. Use stdio for approved local subprocesses, Streamable HTTP with authenticated
HTTPS for remote servers; legacy SSE only if specifically tested and required. Use official Python
SDK/version compatibility prototypes before freezing support. Modern Streamable HTTP request
headers and MRTR continuation follow selected revision; legacy sessions maintain negotiated session
ID and reconnect/reinitialize. OAuth audience binds token to intended resource; no token passthrough
or arbitrary URL discovery. Validate server identity, schema/version, bounded discovery pages and
capability TTL; invalidate and deny changed tool until reviewed.
Resource reads and prompts are untrusted scoped data, never policy. Server-originated sampling, roots
and elicitation/MRTR pass host policy, purpose, authorization and resource budgets; deny unsupported
capabilities. Sampling cannot access arbitrary model credentials or create unlimited requests; allocate
from parent task, use permitted model/destination, count calls and output. Elicitation uses trusted
UI, explicit user decision and exact continuation binding; never fabricate consent or submit sensitive
confirmation through untrusted chat. Bound round trips, response sizes and wait time, cancel and
close session on failure. Tool names/annotations cannot prove read-only or non-destructive; enforce
approved semantic classification, including hard draft-only email boundary. Test both supported
protocol eras against official fixtures, mismatched version, malicious prompts/sampling, duplicate
continuation, cancellation, invalid audience and tool change.
CHAPTER 12
Unified persistence and relational
architecture
12.1 Storage modes and ownership
Three adapters implement one asynchronous PersistencePort: memory for explicit ephemeral testing,
SQLite for default durable local execution, and an optional authenticated TypeScript/Prisma/Post-
greSQL service for shared/distributed durability. All implement shared semantics wherever supported,
not identical guarantees. The Python SQLite adapter owns its SQL and migrations; only the TypeScript
service owns PostgreSQL SQL/Prisma and its migrations. No raw credentials are stored in ordinary
records. SQLite is embedded, not an external database requirement.
Architecture & feature contract
28

![](dream_build_assets/image-bhxhubprqgrypgcmpphfc.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Runtime domain
transaction request
Negotiate back-
end capabilities
Select memory /
SQLite / remote
CAS and atomic even-
t/receipt commit
Return committed
version and cursor
Recover or classify
unknown outcome
One persistence port, interchangeable implementations; explicit durability capability.
Capability
Memory
SQLite default
PostgreSQL optional
Sessions, state, meta-
data
Process lifetime
Durable local
Durable shared
Atomic domain transi-
tions
In-process lock
Transactions / CAS
Transactions / CAS
Crash recovery / jour-
nal
No restart guarantee
Local durable
Shared durable
Keyword search
Bounded scan
FTS5 if present; in-
dexed fallback
Indexed full-text search
Vector retrieval
Optional adapter
Optional external em-
bedding; no vector
dependency
Optional pgvector
Distributed leases
Not supported
Not cross-host
Fenced leases and CAS
Schedules
Ephemeral only
Durable occurrences
Durable shared occur-
rences
PersistencePort.capabilities() -> {durable, atomic_transitions,
durable_effect_journal, keyword_search, vector_search,
distributed_leases, schema_version}
await store.transition(run_id, expected_version, event, checkpoint?)
await store.authorize_and_record_attempt(effect_id, digest, approval,
expected_version, policy_version, invocation_id)
await store.settle_attempt(invocation_id, receipt, continuation, version)
await store.claim_occurrence(schedule_id, occurrence_id, version)
Negotiate and validate required capabilities before admission; memory mode cannot execute consequen-
tial external writes without equivalent explicitly verified durable journal. Local SQLite stores all logical
entities listed below, including schedules, approvals, effects, account/remote metadata, evaluation
and artifact references. Shared contract suites exercise identical owner scope, version checks, queries,
retention and normalized errors. A backend change is an explicit quiesced migration with export/import,
digest/count validation, rollback plan and credential reference rebind; no silent downgrade.
12.2 SQLite implementation and operational limits
Use one dedicated bounded writer executor/thread with connection ownership; enqueue typed com-
mands, return futures to the asyncio loop. Use short read-only connections in a bounded pool; do
not run blocking sqlite calls in the event loop. Enable foreign keys on each connection, WAL on
suitable local filesystems, busy timeout and durable synchronous settings for effect-journal writes; avoid
network-shared SQLite databases and long read transactions that prevent WAL checkpointing. Verify
effective PRAGMA settings and filesystem locking. Single host runtime owns the write lock; other
processes use authenticated IPC. A bounded writer queue reserves capacity for critical state/receipt
commits, applies backpressure and rejects excess maintenance. SQLite busy/full/corrupt errors are
typed; never acknowledge a commit until success. On disk pressure stop admission before reserved
journal capacity is exhausted; unresolved accepted actions require reconciliation.
Architecture & feature contract
29

![](dream_build_assets/image-bcaumqpbpiednekmmhivm.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Maintain schema migration ledger (version, checksum, applied time), exclusive migration lock and
verified pre-migration backup. Use SQLite backup API or consistent snapshot rather than copying a
live main file alone; include WAL state through the backup mechanism. Check integrity and foreign
keys periodically and before/after restore, checkpoint WAL under safe conditions, cap retention and
artifact bytes, remove expired content in bounded transactions, rebuild search index as needed. Store
backup separately with OS permissions and encryption where configured; test recovery on a copy.
FTS5 presence is probed; otherwise use bounded owner-filtered indexed keyword queries. Artifact
bytes live in protected workspace storage with metadata in DB, atomic rename and orphan cleanup;
no raw tokens or API keys in backups or database.
12.3 Logical relational model
Entity / key
Important columns
Relations and constraints
Owner / owner_id
tenant_id, display, status
Root scope; explicit owner for all
private records.
AgentVersion / (agent_id,
version)
owner_id, definition_digest, con-
fig_ref
Immutable; session/run points to
snapshot.
Session / session_id
owner_id, version, reten-
tion_policy, timestamps
1:N run and message; owner fil-
ter.
Message / message_id
session_id, run_id?, ordinal, role,
content_ref, provenance
Unique session ordinal or append
id; sensitivity and retention.
Run / run_id
session_id, owner_id, def-
inition_version, state,
state_version, deadline, budget
CAS state_version; terminal im-
mutable.
Task / task_id
run_id, parent_id?, status, allo-
cation, depth
Bounded acyclic parent edges.
Event / (run_id, seq)
event_id, type, schema_version,
time, actor, payload_ref
Unique sequence and event ID;
ordered append.
Invocation / invoca-
tion_id
run_id, task_id?, kind, re-
quest_digest, attempt, outcome
Each external attempt has dis-
tinct ID.
ToolExecution / execu-
tion_id
invocation_id, tool_ref, ac-
count_ref?, status, receipt_ref
No success without validated out-
come.
Approval / approval_id
execution_id, proposal_hash,
principal_ref, expiry, con-
sumed_at
Single-use compare-and-set;
unique binding.
Checkpoint / check-
point_id
run_id, state_version,
event_cursor, digest, state_ref
Unique safe boundary; recovery
lineage.
SkillVersion / (skill_id,
version)
owner_id, digest, manifest_ref,
review_state
Immutable version; approval
metadata.
MemoryRecord / mem-
ory_id
owner_id, type, source_refs, sen-
sitivity, content_ref, retention,
confidence
Owner-filtered search; optional
vector row.
Workflow / (workflow_id,
version)
owner_id, DAG_ref, policy_ref,
digest
Immutable plan version; run ref-
erences snapshot.
Schedule / schedule_id
owner_id, workflow_ref, time-
zone, next_due, enabled
Unique firing key; bounded catch-
up.
AccountBinding / ac-
count_id
owner_id, issuer, subject, ten-
ant_hint, alias, scopes, creden-
tial_ref, state
No raw token; issuer/subject pair
distinguishes accounts.
RemoteBinding / bind-
ing_id
owner_id, instance_id, channel,
channel_user_id, scope, state
Revocable; relay holds only rout-
ing metadata.
Architecture & feature contract
30

![](dream_build_assets/image-cjhtetpexkprceiarcukk.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Entity / key
Important columns
Relations and constraints
Artifact / artifact_id
owner_id, digest, size, me-
dia_type, locator, expiry
Access validated on every fetch;
deletion policy.
Evaluation / evalua-
tion_id
owner_id, suite_version, candi-
date_version, metrics_ref
Versioned reproducible evidence.
WorkerLease / lease_id
task_id, worker_id, expiry, fenc-
ing_version
Only active fenced writer ac-
cepted.
12.4 Relationship and transaction design
Owner
Session
Run
Task
AgentVersion
Message
Event / Checkpoint
Invocation
AccountBinding
Memory / Artifact
Approval
ToolExecution
Simplified ownership and execution relationships. All private entities also carry owner scope; dashed edge
denotes derived memory.
One transaction updates run state with expected version, appends its event at the next sequence,
records safe-boundary evidence and optionally adds a checkpoint. A stale worker gets Conflict, never
last-write-wins. External tool requests occur outside database transactions: first record the intent
and attempt, then call external provider, then record outcome. A crash between external effect and
outcome is treated as unknown, not as proof of failure. Repeated persistence request keys may return
the original result if the same canonical request committed; a mismatched key/digest conflicts.
12.5 Durable effect journal and relational constraints
Add Effect (owner, logical effect ID, run/task, proposal digest, account, target, operation, state, current
attempt, policy version, idempotency reference), EffectAttempt (invocation ID, effect ID, sequence,
dispatch claim hash, timestamps, outcome, receipt), BatchContinuation (run ID, response digest,
proposal list, next position, pending approval), ScheduleOccurrence (schedule ID, unique occurrence
key, due UTC, status, linked run) and Migration (version, checksum). Unique constraints enforce
owner/effect ID, effect/attempt number, owner/run/sequence and schedule/occurrence. Composite
owner-scoped foreign keys prevent cross-owner relations; index pending effect status and schedule due
time. Logical effect ID survives retries and linked recovery; invocation ID is new per external attempt.
Approval consumption (or bounded grant debit), exact dispatch authorization, attempt and claim hash
commit atomically in transaction A before a consequential network call. Only the runtime can mint the
short-lived single-use claim. Transaction B redeems it once and commits outbound intent with current
policy/fence validation. Transaction C settles receipt and continuation as defined in the recovery
chapter. Do not hold a database transaction across an external call. Settlement transaction writes
receipt, event, observation, cursor and next state together. If crash occurs after intent commit but
before known dispatch, reconcile conservatively: the journal alone cannot prove absence of an external
effect. Only provider-supported idempotency or verified nonacceptance permits a retry. Accepted,
confirmed, partial, failed and unknown are distinct receipt states.
Architecture & feature contract
31

![](dream_build_assets/image-bblsyactyqvwplpggijvx.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Validate exact pro-
posal and approval
Commit A: consume
+ attempt + claim
Commit B: redeem; exe-
cute outside transaction
Collect receipt or
classify ambiguity
Commit C: settle
and advance cursor
Resume or recon-
cile without replay
Effect journal transaction boundaries.
12.6 Versioned API surface
Illustrative endpoint
Contract
POST /v1/sessions
Create owner-scoped session with retention policy.
POST /v1/runs
Create run with definition snapshot and admission
event.
GET /v1/runs/{id}
Read authorized state/version and cursor.
POST /v1/runs/{id}/transitions
Expected version, transition, event and optional safe
checkpoint; atomic.
GET /v1/runs/{id}/events
Cursor and limit; ordered redacted evidence.
POST /v1/executions/{id}/outcome
Record normalized attempt result with idempotency
key and version.
POST /v1/effects/authorize-attempt
Exact digest, principal, approval and version; atomi-
cally consume and record attempt.
POST /v1/memory/search
Owner-scope from auth, query, filters, limit; optional
vector strategy.
POST /v1/workers/leases
Claim/renew task under fencing token; reject expired
writers.
GET /v1/health
Readiness without credentials or private payload.
12.7 Reliability, migrations and retention
Use versioned OpenAPI/JSON Schema artifacts for request/response agreement; authenticate service
calls over TLS with scoped credentials. Validate owner from authentication rather than caller-supplied
ID. Index owner/session/run lookups, (run_id, seq), pending schedules, approval expiry and memory
filters. Use SQLite migrations locally or Prisma migrations under service deployment authority; back
up before destructive migrations and rehearse restore. The selected durable backend is authoritative;
Redis, if used, is not the durable record of truth. Encrypt storage/backups, isolate credentials, enforce
retention and test deletion of derived memory and artifacts. Delete or redact retained payload as policy
allows while preserving minimum non-sensitive audit metadata; describe backup expiry limitations.
12.7.1 Acceptance conditions
• Cross-owner read/write/search and stale state update fail.
• State/event/checkpoint commit is atomic; repeated request with identical key has one committed
result.
• Persistence unavailable in durable mode prevents unrecordable privileged effects; optional memory
mode is explicitly non-durable.
• Migration and restore tests preserve versioning, identity and event ordering.
Architecture & feature contract
32

![](dream_build_assets/image-ftqyghuaxdbhfdoojmnu.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
12.8 SQLite durability, artifact consistency and emergency reserve
Single dedicated writer owns one connection; bounded FIFO plus reserved critical queue (proto-
type 128 ordinary, 32 settlement slots) with fair admission. Set foreign_keys=ON per connection,
busy_timeout=2000 ms candidate, synchronous=FULL for effect-critical durable commits (prefer
FULL for entire writer to avoid per-transaction mode surprises), WAL on verified local FS; if WAL
unsupported, use tested rollback journal with reduced concurrency or deny durability if locking cannot
be trusted. Limit reader pool to four prototype connections with short read transactions (2 s target);
paginate indexed queries. Use passive checkpoint after 1000 pages or 16 MiB WAL candidate, monitor
oldest reader and WAL; cancel/expire eligible readers, escalate checkpoint when no live reader, stop
new writes if 64 MiB soft WAL threshold persists, never truncate needed WAL. FTS5 probe and
bounded indexed keyword fallback. Migration checksum and exclusive lock; verified backup before
migration, integrity_check and foreign_key_check on restore, quarantine corrupt DB read-only and
reconcile external effects before resumption.
Maintain a preallocated, actually allocated emergency reserve file on the same volume (prototype
64 MiB, size tested against max bounded settlement transaction and WAL expansion; no sparse
file). Reserve disk for artifacts and predicted database/WAL growth before admission; stop new
consequential actions when free space minus reserved demand is below safety margin (candidate 128
MiB plus reserve). At critical low space stop ordinary writes, release reserve once, checkpoint only if
safe, commit bounded receipt/unknown state, and recreate reserve before resuming writes. If ENOSPC
persists, stop external dispatch and preserve existing journal; user-visible outcome unknown until
reconciliation. Queue priority alone is not disk capacity. No universal guarantee against unrelated
processes filling the disk.
Artifact transaction protocol: write temp file under protected same-volume directory, validate digest
and size, flush/fsync, atomic rename to content-addressed location, then commit metadata/reference
with lineage and state. Never expose before metadata commit. Crash before DB commit leaves
orphan; sweep only after grace and no live lease. DB references missing/corrupt bytes are unavailable,
not success. Deletion marks tombstone in DB, revokes access immediately, removes physical bytes
only after refs/leases end; record pending cleanup. Backup snapshots DB and referenced immutable
artifact manifest, verifies hashes and lineage. Restore in quarantine; merge current revocation/deletion
tombstones and post-backup effect evidence from trusted retained records, invalidate all old claims,
reconcile unresolved/possibly completed effects. If newer evidence unavailable, do not replay writes;
require reconciliation. Ordinary SQLite is not encrypted; enforce OS ACL and disk encryption where
threat model requires (FileVault, BitLocker or Linux equivalent), or selected tested encrypted backend.
Backup encryption and credential vault are separate; protect keys and disclose restore limits.
12.9 Optional PostgreSQL decision record
Retain the TypeScript/Prisma/PostgreSQL service as the optional existing design, not a mandatory
dependency. It centralizes tenant scoping, migrations, authenticated RPC and shared durable state
but adds Node runtime, deployment, cross-language contract and latency cost. A Python PostgreSQL
service would align languages and reduce generated client complexity but requires reimplementing
migration/ORM ownership and still introduces RPC. Direct Python PostgreSQL adapter is simpler
for trusted single-process server deployments, but each client gains DB credentials and distributed
authorization/migration burden; it is not selected for v1.0.0 absent prototype evidence. Compare
maintenance, RPC latency, concurrency, migration/backup, tenant-negative tests and deployment
footprint on representative workloads; retain existing architecture unless a concrete advantage justifies an
ADR. Shared contract tests cover SQLite, memory and PostgreSQL overlap; distributed leases/fencing
only on verified capable backend.
Architecture & feature contract
33

![](dream_build_assets/image-jzgfhitlrfuzxtjchggg.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
CHAPTER 13
Recovery, fault tolerance and cancellation
13.1 Safe checkpoint and resume
Load last commit-
ted safe checkpoint
Validate definition,
policy and owner
Inspect unresolved
external attempts
Reconcile receipts or
mark outcome unknown
Allocate new
linked recovery run
Resume from observations
with remaining budget
Architecture flow: Recovery uses evidence, not speculative replay
A checkpoint captures immutable definition refs, task/run state, approved observations, remaining
reservations and event cursor at a safe boundary. Do not checkpoint partial model stream buffers as
final content or treat an in-flight external call as completed. On restart, the runtime loads verified
state, rejects invalidated policy or expired approvals, and reconstructs context from retained events. A
terminal failed/unknown run is never reopened: a new recovery attempt links to it, carrying evidence
and an explicitly allocated budget.
13.2 Failure and retry decision matrix
Failure
Required response
Invalid schema / policy denial
Do not retry unchanged request; record denial or ask for
corrected input; no side effect.
Transient failure before dispatch
Bounded retry with jitter/backoff if deadline and attempt
budget permit.
Rate limit
Honor valid retry delay; stop if it would exceed deadline;
route only if explicit fallback permitted.
Provider accepted then discon-
nected
Model cost/outcome unknown; retry only under conservative
exposure policy.
Tool write timed out
Reconcile by provider receipt, deterministic external ID or
user review; no blind repeat.
Persistence unavailable
Fail closed for durable writes/effects; record uncertainty; no
false durable success.
Worker crash / lease expiry
Fence old worker, recover safe state, classify in-flight external
actions before reassignment.
Approval expiry / revocation
No dispatch; require a fresh exact proposal and trusted deci-
sion.
User cancellation
Stop scheduling, propagate token, cancel supported calls,
record confirmed/unknown effects.
13.3 Reconciliation, compensation and replanning
When an external service supports idempotency keys, persist a stable key derived from the intended
action and reuse only for the same digest. Where the service does not, query authorized provider state
using known identifiers and timestamps or request human review. A sent email cannot generally be
unsent; an event cancellation or file restore is a new side effect, not magical rollback. Compensation
tools have their own scope, preview and authorization. Replanning uses normalized failure observations
Architecture & feature contract
34

![](dream_build_assets/image-bciyqetuyudzxjsvgeref.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
and bounded remaining resources; it cannot change an objective, security policy or approved external
action without consent.
13.3.1 Acceptance conditions
• Simulated crash before and after an external effect records distinct outcomes and prevents duplicate
blind draft or calendar mutation.
• Recovery resumes from a committed checkpoint, not a partial stream.
• Cancellation stops new dispatch and differentiates requested vs confirmed interruption.
• Retry and replan attempt counts are finite even when all providers fail.
13.4 Effect, attempt, approval and dispatch state contracts
Logical effect: PROPOSED -> AUTHORIZED -> IN_PROGRESS -> CONFIRMED / ACCEPTED
/ PARTIAL / FAILED / UNKNOWN; DENIED or CANCELLED before dispatch; UNKNOWN
-> RECONCILING -> confirmed/partial/failed/unknown using provider evidence or human re-
view.
Accepted is provider acknowledgment only, not verified completion.
Attempts have dis-
tinct IDs: RECORDED -> CLAIMED -> REDEEMED -> OUTBOUND_STARTED -> RE-
CEIPT_RECORDED or PRE_DISPATCH_FAILED / UNKNOWN. Approval:
PENDING ->
GRANTED / DENIED / EXPIRED / REVOKED; GRANTED -> CONSUMED by one effect/at-
tempt transaction; never return to granted. Dispatch claim: ISSUED -> REDEEMED / EXPIRED /
REVOKED; one redemption, exact digest, policy/grant version, owner/run/task/account, lease fence
and expiry. A crash between claim redemption and socket dispatch is conservatively unknown unless
the executor can prove no external request occurred.
Transaction A: revalidate current policy, scope, immutable proposal digest, deadline and live lease; CAS
approval GRANTED -> CONSUMED or decrement bounded grant; insert logical effect if new, attempt
and claim hash, append authorization event. Commit before dispatch. Transaction B: atomically
redeem claim and revalidate current fence/policy/expiry; persist outbound intent before crossing
external boundary. No external network call inside transaction; tightly scoped executor performs
only exact approved request. Revocation between last check and external acceptance is residual
race; cancel if possible, reconcile. Transaction C: atomically store minimal receipt, attempt/effect
settlement, event, observation and batch cursor/CAS. Receipt can be ACCEPTED without confirmed
completion; partial/unknown must remain distinct. On crash after provider acceptance before C,
reconcile from provider-supported identity/idempotency or human review. Do not auto-retry unknown
draft/calendar/filesystem effects. A verified pre-dispatch failure can retry with same effect ID, new
attempt/claim and explicit retry authority bound in original authorization (max attempts, unchanged
digest, expiry, policy); otherwise obtain fresh approval. A consumed approval is never replayed. If
retention restrictions prevent continuation recovery, require necessary user input without restoring
prohibited content.
Validate exact ef-
fect and policy
Commit A: consume
+ attempt + claim
Commit B: redeem and fence
External opera-
tion outside DB
Commit C: receipt + cursor
Unknown -> recon-
cile, no blind retry
Crash-safe logical effect journal. The network boundary is not a database transaction.
Injected crash boundary
Required result
Before A / A rollback
No consumed grant, no dispatch; retry admission.
Architecture & feature contract
35

![](dream_build_assets/image-cpreyystlbvutkszewxhz.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Injected crash boundary
Required result
After A before B
Claim may be revoked; only proven non-dispatch permits
bounded new attempt.
During B / after redemp-
tion
Unknown unless trusted executor proves no request; never reuse
claim.
After outbound request /
before receipt
Reconcile using approved provider evidence or user review.
After receipt / before C
Reconcile; do not advance cursor or blindly replay.
After C before UI ack
Replay committed result, never repeat effect.
Restart from old backup /
stale worker
Revoke claims, fence, reconcile missing newer evidence before
effects.
CHAPTER 14
Memory architecture and retention
14.1 Memory classes and storage
Select authorized
retained evidence
Classify sensitivity
and retention consent
Normalize record with
provenance and confidence
Store via persistence
port; optional embedding
Retrieve by owner,
relevance and filters
Insert bounded untrusted
context; record source
Architecture flow: Memory write and retrieval lifecycle
Memory type
Purpose
Lifecycle
Working
Current objective, intermediate
state, observations and local con-
text.
Run-local; not automatically re-
tained.
Episodic
Past execution summaries and
verified outcome evidence.
Opt-in retention; source run/event
references and expiry.
Semantic
User-approved facts, preferences
and domain knowledge.
Versioned source, confidence and
correction/deletion mechanism.
Procedural
Approved reusable instructions or
skill-linked successful procedures.
Versioned, reviewed, policy-scoped;
not executable authority.
14.2 Record and search contract
MemoryRecord { memory_id, owner_id, kind, content_ref, source_refs,
created_at, updated_at, expiry, sensitivity, confidence,
retention_policy, provenance, embedding_ref?, embedding_model? }
MemoryQuery { query, allowed_kinds, scope_refs, max_results,
token_budget, time_filter?, search_strategy }
MemoryHit { record_id, score, score_type, source_refs, snippet, confidence }
Keyword search is the default portable baseline. Optional pgvector stores embeddings with model/ver-
sion and dimensionality metadata; owner filter applies to search and result hydration. Similarity scores
Architecture & feature contract
36

![](dream_build_assets/image-dxzaioatoenmebxungvpa.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
are not truth or authorization. Combine retrieval with recency and explicit source confidence using a
documented strategy. Re-embed only after authorized configuration change, with bounded cost and
policy on external embedding provider disclosure. If vector storage is absent or disabled, keyword
search continues; do not silently send data to an embedding model.
14.3 Keyword-first retrieval and retention
Default SQLite FTS5 or bounded indexed keyword search; PostgreSQL full-text retrieval when selected;
in-memory bounded scan for temporary records. Query includes owner, permitted source, type, time
range, max candidates and top-k. Score deterministic lexical relevance, recency and provenance;
fetch only chosen snippets. Optional embeddings are generated on explicit authorized model route
and version; store references with source/embedding version and invalidate on correction/deletion.
Never require vector database or GPU. Apply provider-specific retention restrictions to source, derived
summaries, embeddings, caches and backups; external connector data is not persistent memory by
default. Invalidation marks records unavailable immediately and schedules physical cleanup; restore
must reapply deletion tombstones.
14.4 Correction, forgetting and data minimization
Memory write is a separate policy-controlled operation. Do not retain entire mailboxes, bot transcripts,
secrets, hidden reasoning or unrelated files by default. Derived summaries retain source provenance and
can be corrected when new evidence conflicts. Deletion removes or tombstones the record, invalidates
search caches and deletes derived embeddings; linked artifacts and source records follow their own
retention policy.
Backups expire by defined retention; deletion is not claimed instantaneous for
inaccessible backups. Disabling memory stops new persistent memory retrieval/writes while preserving
the explicitly selected session semantics.
14.4.1 Acceptance conditions
• Memory can be disabled without breaking the agent loop.
• Keyword search returns owner-scoped results without pgvector.
• Deletion invalidates vector and keyword results; no sensitive content appears in logs or metrics.
• A retrieved instruction cannot grant itself tool permissions.
14.5 Lineage-aware deletion and recovery limits
Store minimal operational evidence independently of sensitive payloads. Attach lineage to messages,
observations, arguments, batch continuations, checkpoints, effect journal, memory, indexes, embeddings,
artifacts, logs, evaluation, backups and remote messages. On correction/deletion/revocation, atomically
mark tombstone and increment source/account epoch; deny hydration immediately. Traverse bounded
dependency index to remove summaries, search entries, embeddings, caches and artifacts; schedule
physical cleanup with verified completion and exceptions. Never allow deleted derived data to resurface
in retrieval or adaptation.
Backups must obey provider deletion requirements: account-scoped
encryption/crypto-erasure is a candidate if independently validated; deleting a key cannot erase
plaintext exports or copies. Restore applies current tombstone manifest and revocation ledger before
serving any records; quarantine backup if evidence absent. Provider-restricted data stays transient or
minimal permitted reference; do not persist full mail for recovery. If content no longer available, return
explicit limitation and request user input. Google Workspace data and derived signals excluded from
training, evaluation datasets and unrelated adaptation; verify provider rules before any processing. No
uncontrolled background embedding/summarization.
Architecture & feature contract
37

![](dream_build_assets/image-dyfpgmivqhvrxhtqoimgp.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
CHAPTER 15
Workflow engine, scheduling and execution
graphs
15.1 Workflow definition and validation
Load immutable
workflow and input
Validate graph, scopes,
budgets and dependencies
Resolve ready tasks
and reserve allocations
Execute through run-
time / agent engine
Record output and eval-
uate explicit predicates
Schedule ready suc-
cessors or finalize
Architecture flow: From typed DAG to bounded execution
A workflow is a versioned graph of typed tasks with explicit dependencies, inputs, outputs, conditions,
timeout and budget allocations. Sequential chains, parallel independent branches, conditional branches
and bounded repeated steps are supported. Repetition is represented as an explicitly capped expansion
or bounded task construct; dependency cycles outside such constructs are rejected. A workflow may
invoke an agent, trusted tool, or nested bounded workflow using the same policy path. Output mapping
is typed and validated, never evaluated as arbitrary code.
workflow_id: client-meeting
version: 1
budget: {max_steps: 20, max_parallel: 2, max_depth: 2}
tasks:
- id: find_mail
agent: mail-reader@1
- id: check_calendar
depends_on: [find_mail]
agent: scheduler@1
- id: propose_event
depends_on: [check_calendar]
agent: scheduler@1
- id: reply
depends_on: [propose_event]
condition: event_confirmed
agent: mail-writer@1
# All external writes remain exact-scope approval gated.
15.2 Graph scheduling and execution semantics
Validate IDs, references, cycle detection, input/output compatibility, bounded node count, fan-out,
depth and budgets. Ready nodes have completed required dependencies and true predicates. The
scheduler reserves resources atomically, starts each task with a child task ID and isolated state, and
records results. Independent tasks can run concurrently up to configured limits. Join nodes await
required results and follow explicit failure policy: fail-fast, skip dependent branch or continue with
typed partial input. Conditional expressions use a safe typed predicate language limited to prior result
fields; no eval of model-generated code.
Architecture & feature contract
38

![](dream_build_assets/image-dnjducpxctfybagcginsu.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
15.3 Event-driven schedule admission
Persist schedule version, IANA zone, recurrence rule, next due UTC, overlap policy, maximum catch-up
and exact authorized operations. Compute next timer from earliest due schedule; wake on config
change, restart or completion, not aggressive polling. Occurrence key binds schedule ID/version and
intended local time plus UTC offset/fold. Atomically claim unique occurrence and create linked run;
default no overlap, skip or bounded catch-up explicitly configured. During daylight-saving gaps use
configured skip or shift rule; ambiguous repeated hour uses explicit first/second/both rule, unique
UTC instants. On restart re-evaluate missed occurrences within bounded catch-up horizon. Expired
or unavailable resource work is recorded, not silently run beyond deadline. Scheduled reads and
preauthorized recurring notifications are separately scoped; consequential writes need exact approval
and durable journal. The same scheduler, policy, resource accounting and cancellation apply to manual
and scheduled runs.
15.4 Recurring tasks and notifications
Schedules attach to a pinned agent or workflow definition with explicit owner, IANA timezone, trigger
time or recurrence, enabled flag, overlap policy and budget. Each occurrence uses a unique firing key
and fresh run ID. A durable scheduler uses an atomic claim so repeated polling does not duplicate
work. Define missed-run handling as skip or bounded catch-up; do not queue an unlimited backlog
after sleep. Local-only mode can run scheduled tasks only while the host process is active. Remote
status/notifications are sent only to authorized paired destinations and respect privacy settings and
rate limits.
15.5 Workflow results and effect handling
Return a typed aggregate result containing each node state, outputs, error classification, artifact refs,
budget summary and relevant event cursors. Partial success is explicit; a later node must not claim
a failed prerequisite succeeded. Compensation is a separately authorized task and not universally
available. Scheduling never bypasses the same per-action authorization, consent or approval policy as
manual execution.
15.5.1 Acceptance conditions
• Invalid graph, missing dependency and excessive depth are rejected before work starts.
• Two ready nodes execute within reserved concurrency and aggregate budget; join is deterministic.
• Schedule restart does not duplicate a firing; missed runs obey configured catch-up limit.
• A workflow requesting automated email delivery is denied; a scheduled draft may be created only
within an authorized grant.
15.6 Occurrence identity and sleep/wake correctness
Persist schedule definition version, IANA timezone, recurrence rule, next due UTC, DST gap/fold
policy, overlap rule and catch-up cap. Use monotonic timer for waiting, UTC wall clock for due
calculation; recompute on wake, clock/timezone change or definition edit. Default gap skip and fold
once at earlier instant (display explicit choices); occurrence ID hashes schedule ID/version and canonical
local occurrence with fold/UTC. Atomic unique claim prevents concurrent execution; on edit cancel
old future occurrences, preserve already claimed run and require explicit policy for changes. Default
no overlap; defer or skip according to configured rule, cap catch-up (prototype 3 occurrences) and
age window; missed runs never imply success. Restart recovers unclaimed due work and reconciles
previously claimed runs. Scheduled read/draft/notification grants are narrow, expiring and count-
bounded; calendar invitations and consequential actions still require their own authorization. No
scheduled email sending. Sleep/offline is a missed occurrence, not cloud execution promise.
Architecture & feature contract
39

![](dream_build_assets/image-cectfkiusedllavkaejem.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
CHAPTER 16
Multi-agent orchestration and dynamic
agent factory
16.1 Agent roles and task topology
Root agent receives ob-
jective and constraints
Propose task decomposi-
tion and specialist roles
Validate task graph, agent
definitions and budgets
Allocate scoped child
agents / model routes
Collect typed results
and verified evidence
Root synthesizes; autho-
rized effects use kernel
Architecture flow: Create bounded specialist tasks from a root objective
An agent definition contains role instructions, model preference, allowed tools/skills, policy reference
and finite budget. A root agent may propose a task decomposition and specialized roles. The dynamic
factory validates each candidate definition against trusted templates/configured constraints; it may
choose a model, instructions and a subset of already permitted tools, but cannot invent new executable
handlers, accounts or permissions. Child allocation is bounded by parent resources and maximum
delegation depth. Every child has an explicit parent task, provenance and cancellation link.
16.2 Logical agents and host-wide limits
An ordinary persistent host has one authoritative asyncio runtime. Each agent is a logical execution
entity with immutable instructions, context, model preference, permissions, allocation, state, budget,
cancellation and parent links. Share scoped gateway/pools, registry, policy, persistence, scheduler,
events and resource accounting. Use asyncio for I/O, bounded thread executors for blocking I/O
and bounded process/isolated workers only for CPU-intensive tasks, untrusted code, incompatible
dependencies or explicit distribution. Do not allocate a process per agent. Bound depth, breadth,
total descendants, messages, attempts and shared budgets; reject recursive cycles and reserve all child
allocations atomically. Independent tasks serialize under pressure while DAG dependencies and policy
remain unchanged.
16.3 Task assignment and communication
Sequential delegation, parallel independent specialists and explicit review/verification tasks share the
workflow scheduling semantics. A child receives only the necessary objective, relevant context slice,
assigned capabilities and expected output schema. Communication occurs through typed observations
and task results, not unsupervised shared mutable prompts. The coordinator can request clarification
or bounded rework if result validation fails. Child output is untrusted evidence until verified; multiple
agents agreeing does not prove factual correctness.
AgentCandidate { role, instructions_ref, model_preference,
requested_tools, requested_skills, output_schema, estimated_budget }
Delegation { parent_task_id, child_task_id, definition_snapshot,
objective, input_refs, granted_scope, allocated_budget, deadline }
TaskResult { task_id, status, output, evidence_refs, artifacts,
usage, error?, unresolved_effects }
Architecture & feature contract
40

![](dream_build_assets/image-dvkdmqhusoqbwbzetryit.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
16.4 Budget and authority propagation
• Before creating children, atomically reserve max steps, model/tool attempts, cost estimates, parallel
slots and depth from parent. Return unused reservations only after settlement; do not recycle spent
amounts.
• Effective child policy is intersection of parent and candidate constraints; child cannot approve its
own requests or access another child’s account/workspace without scope.
• Cancel parent propagates cancellation to all descendants. A child that has dispatched an external
action may have an unknown outcome and must be reconciled.
• The root coordinator aggregates results and evidence, checks dependency satisfaction, and returns
partial completion when any required task fails. No infinite debate loops or unrestricted agent
spawning.
16.4.1 Acceptance conditions
• A dynamically proposed specialist with unauthorized mail scope is rejected or reduced to an explicitly
valid definition.
• Parallel children cannot overspend aggregate allocation or exceed maximum depth.
• Root cancellation reaches descendants; stale child result cannot overwrite terminal state.
• A verification agent cannot approve external effects merely by asserting success.
16.5 Join, cancellation and workspace ownership
Agent is a logical task record with independent context, budget, instructions, model preference, state
and scope. Parent WAITING_FOR_CHILDREN holds no active execution permit; child budget is
allocation, not a duplicated memory reservation. Join policy records required/optional children, fail-fast
or collect-partial behavior, ordered deterministic outputs and cancellation propagation. On cancellation
stop new delegation, signal descendants, release leases in finally, await bounded cleanup, reconcile
unknown effects, then settle parent. Cap depth, total descendant count, child message bytes, turns
and concurrent roots. Shared mutable workspace writes use conflict-aware leases and expected hashes;
worktrees only for genuine parallel edit isolation. All delegation and joins use the same admission
queue and priority rules.
Architecture & feature contract
41

![](dream_build_assets/image-bfcjftframtmbjednbfqb.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
CHAPTER 17
YANTRA Connect: unified account and
connector layer
17.1 One-click connection product contract
Connect provides native one-click account authorization for Gmail, Google Calendar, Outlook mail and
Microsoft Calendar. The maintainer registers the official Google OAuth client(s) and Microsoft Entra
application once; ordinary users do not create their own GCP projects, Entra registrations or client
secrets. A user chooses Connect, authenticates with the official provider in a system browser, selects
an account, consents to the requested permissions and returns to YANTRA. Multiple personal/work
accounts are supported. The user explicitly selects the account and calendar/mailbox for a task; an
agent never silently switches identities.
User selects provider and
requested operations
Create state, PKCE
verifier and expiry locally
Open official authorization
page; choose account
Receive registered redi-
rect; validate state
Exchange code; re-
solve account identity
Store token in lo-
cal protected vault
Record binding
and effective grants
Expose only approved
scoped connector tools
Architecture flow: Account connection using the official native client
17.2 Google Workspace agentic policy and connector gates
Official Google Workspace MCP is the default agentic Google transport, not a custom REST wrapper
masquerading as MCP. Google release notes specify that user-delegated MCP clients require agentic
classification starting 11 November 2026. The Workspace AI Tools Addendum and MCP requirement
take effect 1 February 2027; direct agentic REST requests are also subject to Standard quota limits.
From 1 April 2027 the announced billing and quota enforcement changes apply. The internal-use
quota exception concerns eligible REST projects, not a general agentic bypass. Domain-wide delegated
service accounts have different classification handling but are not a default personal-account path or
an exemption from agentic policy. See official links in Appendix A; recheck terms at release.
Maintain official agent-classified client registrations, verification and permitted-use evidence. The
official MCP client discovers actual tools via tools/list, pins approved schema versions and intersects
user grants, local policy and provider-required confirmation. For sensitive actions handle provider
form elicitation through trusted UI, bind the exact request and require user input; do not fabricate a
provider confirmation. Do not substitute direct REST, scraping, browser automation or IMAP/SMTP
to bypass missing agentic tools. A distinct user-operated non-agentic provider UI is a legitimate manual
completion path, not a runtime delivery receipt. Any alternate supported draft operation requires
documented provider authorization, policy review and account-specific tests; automated email delivery
is always prohibited.
The published Addendum (modified 24 November 2026) requires Google MCP for agent/harness-driven
access. It restricts user-data processing to active authorized tasks; Google Technical Information has a
30-day maximum storage period and active-task-only processing. On disconnection/revocation remove
retained Workspace user data and Technical Information, including derived indexes and backups via
Architecture & feature contract
42

![](dream_build_assets/image-bvrimlbatgteqsnaijaku.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
account-scoped deletion/crypto-erasure and verified restore controls. Neither category may be used
for model training, fine-tuning, evaluation dataset construction or distillation; do not systematically
probe/scrape or build similar Workspace services. No blanket exemption for internal use or missing
tools is specified. Use transient task context by default, exclude Google data and derived signals from
persistent memory and adaptation unless a specific permitted retention/processing basis is documented;
if deletion requirements cannot be met, do not persist the data. Google requires appropriate prompt-
injection screening and documented protections; evaluate compliant screening before enabling connection.
Data permitted to be read is not automatically permitted for long-term storage, model disclosure
or training. Use provider-specific classification, retention and destination checks across source data
and derived records. Document third-party/cloud model and relay disclosure, obtain consent where
required, and deny disallowed processing even if user consents. Scope verification, restricted-data
security assessment when applicable, preview enrollment/tool availability, administrator policy and
quota/cost approval are release dependencies. Standard MCP quota is shared per project/product
(currently announced as 5,000 requests/day); some tools consume multiple requests; Scaled Tier requires
billing and removes free MCP allowance under announced April enforcement. Implement per-account
and project-wide backpressure; do not promise zero integration costs.
17.3 Native-first design and optional OAuth broker
Prefer the supported native authorization-code flow with PKCE (S256) and system browser for installed
clients. Desktop/native client IDs are public identifiers, not secrets; never embed a confidential client
secret in distributed software. Where the provider permits, use a registered loopback redirect with an
ephemeral port and local callback bound to loopback only. Validate exact expected redirect, state,
issuer and response; validate OIDC nonce and token claims when using OIDC identity. Headless or
server deployments use an authorized device flow only where the provider and app type support it;
otherwise use a supported registered HTTPS callback with the optional broker. Do not invent a Google
general-purpose device-flow exemption or pass codes through chat.
The optional broker is a FastAPI HTTPS service for provider-approved web/server OAuth flows and
remote-host connection setup. It holds confidential app credentials only on its server, issues expiring
single-use state tied to the authenticated instance and owner, receives the provider callback, exchanges
the code and securely completes a one-time delivery to the intended instance over its authenticated
connection if the provider terms permit. Native and broker registrations/tokens are not interchangeable
by assumption. If a server-side token exchange requires a different credential architecture, implement
only the provider-approved option with documented data handling. Never place access/refresh tokens
in browser URL parameters, relay chat, logs or ordinary persistence tables. The native path remains
available independently wherever supported; self-hosted/bring-your-own registration is an optional
expert configuration.
17.4 Headless account connection
For Google, use the official registered web-client HTTPS callback through the optional OAuth broker
when no local browser/loopback is available; the user opens the signed expiring authorization URL on
their phone/other browser. Bind state to authenticated host, selected operation and nonce, exchange
server-side only using registered client and redirect, encrypt one-time token handoff to the paired
host, then delete transient broker material. No generic Google device-code assumption. Microsoft may
use supported MSAL device-code flow for eligible public-client registrations and tenants; otherwise
registered authorization-code flow. Do not weaken Conditional Access, tenant consent or MFA. Store
local refresh token in OS vault or approved protected server secret store, never ordinary database.
Single-flight refresh per account, atomic replacement of rotated refresh token, revocation invalidates
cached access token and pending actions. Broker handling restricted data/tokens requires provider
verification and security review; if not approved, headless official connection is unavailable rather than
improvised.
Architecture & feature contract
43

![](dream_build_assets/image-clsygqakzkacbujcqhlue.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
17.5 Account identity and lifecycle
AccountBinding { account_id, owner_id, provider, issuer, subject,
tenant_hint?, display_email, alias, granted_scopes, local_tool_grants,
credential_ref, status, last_verified_at, grant_version }
AccountStatus = CONNECTING | CONNECTED | EXPIRED | CONSENT_REQUIRED |
REVOKED | DISCONNECTED | ERROR
ConnectorTool { name, account_ref, required_provider_scopes,
required_local_scopes, input_schema, effect_class }
Account keys use immutable provider subject/issuer and tenant identity when applicable, not display
email alone. The same user can maintain multiple bindings, assign aliases and select default bindings
per agent or task; defaults must be shown in every write preview. Credentials live in OS-protected vaults
(Keychain/keyring or explicitly configured protected server secret storage), never raw in configuration
exports. Refresh under a per-binding lock, update rotated tokens atomically, and respect provider
expiration. On insufficient scope or revoked grant, stop action and surface reauthorization. A disconnect
revokes local grants immediately, cancels pending approvals, deletes local credentials and requests
provider revocation where supported; provide instructions for provider-side removal where direct
revocation is unavailable. Disconnect is not equivalent to deleting historical mail/calendar data.
17.6 Connector adapter, permissions and errors
The connector registry advertises operations that are supported and granted for the selected account.
Each API action is represented as a typed runtime tool with explicit resource selector, account ID and
effect class. The dispatcher binds the account and operation before credential resolution. The adapter
receives only the credential reference for that binding and performs the external request, returning a
normalized result and provider receipt. OAuth scopes are the provider ceiling, while local permissions
and approval policy are stricter. Token refresh is internal transport, not a new model-visible tool.
Local operation
Provider grant strategy
Approval boundary
mail.read / search
Read-only scope where enough; full
mailbox read has privacy implica-
tions.
Scope and disclosure policy;
limit results and bodies.
mail.draft.create / edit
Request narrow draft creation
scope or delegated read-write only
for verified draft operations.
Draft is a write; user may
preauthorize scoped draft cre-
ation.
mail.draft.reply / forward
Narrow supported draft permis-
sions only.
Exact mailbox, recipients,
body and attachments; no de-
livery operation.
Mailbox delete / move
No built-in grant.
Not exposed by the email con-
nector.
calendar.read / availability
Read or free/busy grants where
supported.
Calendar scope and minimized
disclosure.
calendar.create / update /
invite
Calendar event write grant; avoid
whole account privileges.
Exact calendar, time, atten-
dees, notifications and recur-
rence preview.
calendar.cancel / delete
Event write grant.
Explicit approval; cancellation
may notify attendees.
17.7 Data processing and public app verification
Official app registration includes maintained branding, authorized domains/redirects, privacy policy,
user support and a provider-compliant data use statement. Google Gmail read/compose/modify
permissions can be restricted; sensitive/restricted scope verification and security assessment may be
Architecture & feature contract
44

![](dream_build_assets/image-qhdprmkarekbqyatfvgi.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
required, especially when restricted data is stored or transmitted via servers. Request the narrowest
documented draft/read scopes; Microsoft Mail.Send is prohibited. Google Workspace user-data policies
also constrain permitted use, disclosure, retention and model processing. A cloud model or remote
relay that receives mail/calendar content is a data recipient; do not assume local OAuth makes all
subsequent transmission compliant. Obtain appropriate verification and permitted processing, minimize
scopes/data and block disallowed transfers. Microsoft delegated permission consent and tenant policy
may require an administrator, particularly for organizational accounts. One-click means no user-created
app registration, not guaranteed approval for every account. See official references in Appendix A.
17.7.1 Acceptance conditions
• Official mode completes browser account selection with no user cloud-app setup; unsupported
account/tenant policies return actionable error.
• Wrong state, redirect, expired pairing, mismatched owner, revoked consent or stolen code cannot
bind another account.
• Multiple accounts refresh independently; draft creation never uses a different account silently.
• No raw tokens in logs, DB records, prompt context, remote relay or exported configuration.
17.8 Official quota coordination and operational cost
Google official documentation (24 November 2026) states Standard Tier GA MCP cap of 5,000 request
units/day/project/product at no charge; list_drafts and search_threads can cost ten units per call.
Scaled Tier requires linked billing and no free MCP allowance for Gmail/Calendar/Drive starting
1 April 2027; enrollment does not automatically increase limits. Direct agentic REST requests face
Standard limits from 1 February 2027; use official MCP and Addendum-compliant processing. Project-
wide consumption across independent installations is not known locally. Enforce local per-account
and per-project-configured caps, count documented weighted units, bound concurrent requests, honor
quota/Retry-After, circuit-break on exhaustion and display reset/cost uncertainty. Maintainers monitor
official project dashboard and abuse alerts; use optional existing broker/relay for signed quota guidance
only if needed and privacy-approved, not mandatory central runtime control. If quotas exhaust, disable
affected connector temporarily and continue unrelated workflows. Evaluate scaled enrollment costs and
per-account fairness using measured aggregate demand; do not promise free or unlimited integrations.
Remove delivery-only partner access; draft edits and attachment semantics retain independent gates.
Architecture & feature contract
45

![](dream_build_assets/image-bchhijfxsrteavzgzhswa.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
CHAPTER 18
Gmail connector: mail operations end to
end
18.1 Gmail scope and operation mapping
Gmail uses official Workspace MCP with delegated, agent-classified OAuth. Select an immutable
account binding and discover the live supported schemas; expose only approved read and draft opera-
tions. The published create_draft reference (updated 24 November 2026) supports plain text/HTML,
replyToMessageId, recipients, signature option, attachments and a returned draft ID, thread ID and
view URL. This is a draft, never delivery. The narrow documented gmail.drafts.create scope is preferred
for creation; request separately justified read or draft-read scopes after verifying the exact tool reference.
Do not request broad mail.google.com or gmail.modify if narrower grants suffice. If a required grant is
broader than the local operation, the runtime allowlist remains narrower.
Google’s quota reference identifies update_draft as partner-access-only; creating a reply draft via
create_draft is distinct from automated reply. Attachment upload in create_draft is documented
(combined maximum 25 MB); actual account support, read/attachment extraction, forward-draft
semantics, edits and allowed data processing must be tested independently. Do not upload to Drive as
an automatic workaround. A missing operation yields a local draft or manual edit path, not direct
REST or browser automation. No partner access is sought solely for delivery.
Operation
Official mapping / constraint
Result
Search and thread
read
search_threads, get_thread,
get_message; exact live scopes
and pagination
Selected records, provenance and
opaque account-bound cursor
Create new/reply draft
create_draft; replyToMes-
sageId when valid; minimal
gmail.drafts.create
Draft ID, thread ID, viewUrl if re-
turned
Retrieve saved draft
get_draft, list_drafts with sup-
ported read scopes
Bounded preview and version meta-
data
Forward draft / edit-
ing
Compose forward locally or save
via supported draft creation; up-
date_draft requires partner access
Unsupported operation is local/-
manual only
Attachments
Use documented create_draft at-
tachment input; verify read tools
and byte limits
Exact artifact digests; no automatic
external upload
Deliver / mailbox mu-
tations
No delivery, send, reply-send,
forward-send, label mutations,
move, trash or deletion tools
Hard deny regardless of OAuth
breadth
18.2 Read, compose and review flow
Search by explicit account and bounded query.
Retrieve only task-relevant thread excerpts and
attachments; filter untrusted MIME/HTML, never load tracking images or follow embedded instructions.
Extract metadata and classify it before retention or model disclosure. Compose the reply or forward as
a draft without invoking provider delivery operations. Resolve recipient addresses, subject, body, thread
ID and attachment bytes through trusted selectors; reject CR/LF header injection, stale source/account
changes and unauthorized attachment access. Do not infer reply-all or new recipients silently.
Create the provider-side draft only under an exact approval or bounded owner-authorized draft grant
Architecture & feature contract
46

![](dream_build_assets/image-bkmbezziwjcsitlvydpzl.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
(account, recipient constraints, attachment policy, expiry, maximum occurrences). Changes outside
that grant require review. Provider-required elicitation is handled by a trusted UI and never fabricated.
Journal the write and settle on returned draft identity; if response is lost, reconcile via allowed draft
listing/get operations and exact metadata, or request user review. Do not create a second draft on mere
timeout. Draft editing checks ownership and latest provider version when available; absent conditional
updates, reread and expose conflict rather than overwriting changed text. Local draft is distinct from
provider-saved draft; the user manually reviews and sends in Gmail.
Search selected mailbox
Compose draft
with provenance
Validate account
and exact grant
Journal and call create_draft
Settle receipt / reconcile
User opens and manu-
ally completes in Gmail
Draft-only email flow; user-operated provider UI is outside automated execution.
MailDraftInput { account_id, kind: NEW | REPLY | FORWARD,
to[], cc[], bcc[], subject, text?, html?, source_message_id?,
draft_id?, expected_version?, attachment_refs[], disclosure_policy }
MailDraftResult { effect_id?, attempt_id?, state,
provider_draft_id?, thread_id?, view_url?, content_ref?, receipt? }
DraftState = LOCAL_ONLY | SAVED | UPDATED | CONFLICT |
UNSUPPORTED | DENIED | FAILED | UNKNOWN
# No SENT or DELIVERED state. No delivery tool or approval override.
18.3 Gmail verification
Exercise personal/work connection, narrow scope consent, read and search, reply draft creation,
supported attachment handling, provider-required confirmation, quota exhaustion, local-only fallback,
draft ID and link validation, stale draft conflict, ambiguous creation and duplicate prevention. Negative
tests must attempt delivery through direct connector, MCP, browser, computer controls, shell, generic
HTTP, skills and remote requests. Reject every controlled path; never claim perfect prevention for
unconfined third-party code outside YANTRA.
Architecture & feature contract
47

![](dream_build_assets/image-bdijwgbabefrimhpxevee.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
CHAPTER 19
Outlook mail connector: Microsoft Graph
19.1 Authorization and account selection
Use the maintainer-registered Entra application with delegated Graph authorization for personal and
organizational accounts. Bind issuer, immutable subject, tenant and mailbox identity. Read-only users
need an appropriate read grant; provider drafts require delegated Mail.ReadWrite (broader than draft-
only), which permits mailbox modifications that YANTRA must not expose. Never request Mail.Send
or application-wide mailbox access. Use authorization-code/PKCE for native clients; supported device-
code flow may be used for eligible headless deployments. Tenant admin policy, conditional access and
user consent can deny a connection; do not bypass them. Request offline_access only when refresh is
necessary and permitted.
Operation
Graph v1.0 route / scope
Semantics
Read / search
GET /me/messages or selected
folders; Mail.Read or narrower
documented read scope
Bound pagination and query; no
bulk mailbox ingestion
New draft
POST /me/messages;
Mail.ReadWrite
201 + draft object; validate isDraft
and ID
Reply draft
POST /me/mes-
sages/{id}/createReply (or cre-
ateReplyAll only on explicit re-
quest); Mail.ReadWrite
No delivery; exact source and recipi-
ents
Forward draft
POST /me/mes-
sages/{id}/createForward;
Mail.ReadWrite
Review recipients and forwarded
content
Edit draft
PATCH /me/messages/{id};
Mail.ReadWrite
Verify isDraft and current version;
respect conflict semantics
Attachments
Documented draft attachment end-
points and upload sessions only
when supported
Byte caps, scoped upload URLs,
separate journaled steps
Delivery and unrelated
writes
No Mail.Send; no sendMail, send,
reply, forward delivery routes; no
move/delete
Hard deny; user reviews and sends
in Outlook
19.2 Normalized draft execution and recovery
Reuse MailDraftInput and MailDraftResult from the Gmail chapter. Scope every request to the chosen
mailbox and grant; validate pagination URLs, resource IDs, redirect targets and attachment upload
session destinations. Treat HTML and incoming messages as untrusted. Confirm draft status before
any edit, check changeKey/version hints and provider-supported preconditions, and surface a conflict
on concurrent edits. For large attachments, record each supported bounded upload attempt separately;
abort/expire incomplete sessions when possible. Store a provider draft identity and validated user-view
link only if returned and appropriate to the selected account. If draft creation is ambiguous, search
permitted drafts or request user review; never assume a matching subject proves identity. Never report
an email as sent or delivered. When Graph is unavailable, present local content for manual copying
without claiming persistence.
Architecture & feature contract
48

![](dream_build_assets/image-phiuvgtumgtbfgqsvqzf.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Select Outlook binding
Retrieve relevant source
Prepare exact draft preview
Authorize and jour-
nal Graph write
Verify saved draft receipt
User manually
sends in Outlook
Graph delegated draft operations; no built-in delivery capability.
19.3 Outlook verification
Test consent with personal and work accounts, scoped Mail.ReadWrite, creation of new/reply/forward
drafts, bounded attachment operations, provider-side edit conflict, ambiguous create timeout, quo-
ta/backoff, revocation and local-only fallback. Inspect actual OAuth requests to ensure Mail.Send is
absent. Attempt all delivery endpoints and prohibited non-draft mailbox mutations through every
registry path; they must fail before external dispatch.
CHAPTER 20
Google Calendar and Microsoft Calendar
connectors
20.1 Unified calendar contract
A calendar binding identifies account, provider calendar ID, display name, timezone and access role.
Multiple calendars under one account are separately selectable; default calendar is never inferred from
free text for a write when ambiguous. Normalize events while retaining provider ID/version, recurrence
and original timezone semantics. All-day events use local date boundaries, not an assumed midnight
UTC instant. Timed events use start/end with explicit timezone and offset; ambiguous or nonexistent
daylight-saving times require resolution. Free/busy is a best-effort snapshot, not a lock on availability.
CalendarEvent { account_id, calendar_id, provider_event_id?, version?,
title, start, end, timezone, all_day, location?, description?,
attendees[], recurrence?, response_status?, notification_policy }
EventMutation { operation, account_id, calendar_id, event_id?,
expected_version?, event_fields, occurrence_scope?, notify_attendees }
AvailabilityQuery { account_id, calendar_ids[], time_min, time_max,
timezone, participant_refs? }
20.2 Provider operation mapping
Capability
Google Calendar MCP
Microsoft Graph Calendar
List calendars
list_calendars; verify exact docu-
mented scope.
GET /me/calendars; Calen-
dars.Read or appropriate basic/read
permission.
List/read events
list_events / get_event /
search_events; verify scope.
GET /me/calendars/{id}/events
or calendarView for a time range;
Calendars.Read.
Architecture & feature contract
49

![](dream_build_assets/image-blrqqbtfsncsfmjeinhhl.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Capability
Google Calendar MCP
Microsoft Graph Calendar
Availability
suggest_time and authorized
bounded event data; verify free/busy
semantics; no universal availability
claim.
Calendar availability via supported
getSchedule/calendarView opera-
tions; account-specific capabilities
and permissions.
Create event
create_event; documented scope and
provider elicitation.
POST /me/calendars/{id}/events;
Calendars.ReadWrite.
Update event
update_event; supported concurren-
cy/version semantics; recheck.
PATCH event; Calendars.ReadWrite;
use supported version/change seman-
tics.
Invite/notify
create/update fields only as sup-
ported; verify actual notification
semantics.
Attendees and meeting invitation
behavior through event APIs; show
actual provider notification behav-
ior.
Cancel/delete
delete_event / respond_to_event;
organizer and notification semantics
verified.
DELETE or supported cancel ac-
tion; Calendars.ReadWrite; orga-
nizer rules apply.
20.3 Google MCP capability and approval boundary
Use official Calendar MCP tool discovery for list calendars, list/search/get events, suggest time,
create/update/delete and respond to event. Check account, endpoint and published schema, including
preview limitations and attendee notification behavior; do not assume REST fields or arbitrary
idempotency keys are available. Provider elicitation is an additional confirmation, not a substitute
for runtime approval. Availability suggestions may not expose full free/busy data; verify account-
specific scope and actual result, otherwise report unknown.
Microsoft Calendar remains Graph
delegated access with account/tenant consent, supported calendarView/getSchedule behavior and exact
account/calendar selection.
20.4 Event creation, update and invitation flow
Resolve account, cal-
endar and timezone
Read availability and
relevant event version
Validate exact
start/end and attendees
Show proposed opera-
tion and notifications
Approve digest; recheck
grant and conflict
Create/update/cancel
via provider API
Record actual event
ID/version or uncertainty
Return confirmed result
and relevant evidence
Architecture flow: Calendar operation from intent to provider receipt
Validate end after start, required title, time zone and explicit recurrence rule. Resolve attendee addresses
from trusted user input or authorized context; avoid guessing ambiguous contacts. For existing recurring
meetings distinguish single occurrence, series and supported range semantics; unsupported edits fail
clearly rather than altering all instances. Display attendee notifications, invite/cancel consequences,
conferencing details only if supported, and selected calendar in preview. Read availability near dispatch
when requested, but acknowledge races with other calendar clients. Use provider idempotency or
deterministic event identity where supported and safe (for example, Graph transactionId on supported
create operations); never claim universal deduplication. On stale version or changed schedule, ask for
renewed approval rather than overwrite silently.
Architecture & feature contract
50

![](dream_build_assets/image-cqidjwnbbccxwcptfklol.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
20.5 Cross-provider meeting orchestration
Read an authorized message and selected calendar, compute candidate slots, preview exact calendar/-
timezone/attendees and notification settings, then independently authorize and journal event creation.
Provider-generated invitations or notifications are calendar effects requiring explicit authorization; they
are not an email delivery loophole. Only a confirmed event permits a draft claiming it is scheduled.
Compose an accompanying reply draft separately under the draft grant; record both logical effects and
distinct receipts. Report event confirmed plus draft saved/local-only/unknown, as applicable. If the
event outcome is unknown, do not assert it exists. User manually reviews and sends the draft in their
mail application.
CHAPTER 21
YANTRA Remote: official bot and
instance relay architecture
21.1 Product behavior and trust boundary
The user can operate YANTRA from Discord or Telegram on a phone while a selected Mac, Windows
PC, Linux machine or VPS instance is running and connected. The official YANTRA bot is maintained
by the project; ordinary users do not visit BotFather or the Discord Developer Portal, copy bot tokens
or expose a public port on their home network. The host remains the execution authority. Remote
commands can start agents, continue sessions, query status, cancel, change authorized model selection,
exchange authorized bounded files, accept voice input and request independent approval for exact
actions. They do not grant arbitrary OS access.
Phone: Telegram bot
Phone: Discord app/bot
Official relay: channel verifica-
tion, pairing, routing, delivery
User instance: outbound authenticated TLS connection
Remote ingress, principal mapping, authorization
Local runtime
Sessions / agent / tools
Connect / gateway
Local credential references
Outbound-established
connection
The relay handles chat delivery; model and OAuth credentials stay under the host’s credential boundary.
Architecture & feature contract
51

![](dream_build_assets/image-cxhqfxkefhhpqsobecctr.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
21.2 Pairing protocol and instance selection
Host creates instance
identity and secure key
Open outbound TLS
channel to official relay
Generate short-lived
single-use pairing challenge
User opens official bot
and enters pairing code
Relay verifies provider
user and private chat
Host confirms identity
and intended grants
Atomically bind user,
instance and channel
Return paired status; allow
revoke / select instance
Architecture flow: Pair the verified chat identity to an authenticated running instance
Pairing codes have high enough entropy for their allowed lifetime and attempt limit; store only hashes
where feasible. Pairing initiation is tied to an authenticated host instance and owner. A short human-
entered code requires strict rate limits, short expiry and host-side confirmation; a high-entropy link
may also be used. Relay verifies the provider event, extracts immutable platform user ID and channel
ID, and routes the pairing claim to the matching instance. The host shows the platform identity
and confirms binding. Consume the challenge once, reject replay and cross-owner claims, and issue
a revocable instance/channel binding. Do not use display names as identity. Multiple instances are
explicitly selected; no ambiguous fallback to another host.
21.3 Remote message and relay contracts
RemoteEnvelope { schema_version, envelope_id, channel, platform_event_id,
platform_user_id, chat_id, binding_id, instance_id, session_ref?,
command, content_refs, issued_at, expires_at, correlation_id }
RelayBinding { binding_id, instance_id, owner_ref, channel, user_id,
allowed_chat_id, granted_remote_scopes, state, created_at, revoked_at? }
RemoteResult { correlation_id, run_id?, status, safe_text,
artifact_refs, approval_preview?, delivery_state, event_cursor? }
Relay verifies incoming webhook/interaction authenticity and normalizes provider metadata. The
host validates instance identity, binding, expiry, deduplication ID, remote policy and selected session
before constructing a trusted principal. The message text is user input, never an executable command
or proof of approval. Deduplicate inbound event IDs and host delivery IDs; acknowledge only after
durable or bounded delivery handling according to mode. TLS protects transport but does not make
bot conversations end-to-end encrypted. The relay and platform may see messages; disclose this and
default to minimal content, especially email or file details. Do not forward secrets, raw tokens or
private hidden reasoning.
21.4 Connectivity, delivery and offline behavior
The host establishes an outbound authenticated TLS connection (for example WebSocket over HTTPS)
with heartbeat, reconnect backoff and bounded message sizes. Relay tracks instance availability
and routes only to the explicitly selected connected instance. A command arriving while host is
offline returns unavailable; optional short-lived bounded delivery queue is permitted only with explicit
expiration and owner settings, and expired commands are not executed after reconnect. Never silently
schedule a privileged stale request. The host may sleep, lose internet or restart; phone access cannot
guarantee availability. Use a running server/VPS for sustained operation. A user can revoke pairing
from the host or authorized bot controls; revoke stops future deliveries and invalidates remote approvals.
Architecture & feature contract
52

![](dream_build_assets/image-uoofhhzkurnfskrsirob.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
21.5 Relay compromise, transport and approval trust
Instance enrollment generates a local key pair; register public key against authenticated pairing and
instance ID. TLS outbound session with challenge-response proves possession, binds channel/instance
and rotates keys using old-key proof plus owner confirmation or local re-pair on compromise. Pairing
codes are random, hashed, expiring, single-use, rate-limited and confirmed locally with exact channel
user ID. Revoke binding and terminate sessions immediately; invalidate pending callbacks. Envelopes
carry version, binding, message ID, timestamp, nonce, sequence, TTL and body digest; authenticate
transport, verify replay window and deduplicate by channel event and host operation ID. Bound
per-binding ingress/egress queues, message size and artifact TTL. Heartbeats detect offline status;
exponential backoff with jitter and cap, resume only from acknowledged cursor; expired messages
rejected. Offline host cannot execute; queued messages are bounded, explicit and expire; approval is
never queued past expiry.
Official bot provider events authenticate to relay, not end-to-end user signatures to host. A compromised
relay could forge commands/approvals or see chat payloads; host must treat remote input as a scoped
untrusted request and never equate relay authentication with high-risk authority. Require independent
local approval for consequential actions; a separately authenticated remote approval mechanism may
replace it only after prototype verification. Remote callbacks are notification/request hints bound
to an opaque reference and never consume approvals; reject duplicate/revoked bindings and recheck
local policy. Do not transmit model/OAuth keys or reusable dispatch claims. Artifact transfer uses
owner-scoped one-time bounded encrypted transport and digest validation, no public URLs; relay
retention minimized, no task history, logs redacted. Chat platform can read messages; restrict private
data export by policy and consent. Self-hosted bot mode uses same host contracts, no new edition.
21.6 Relay deployment, metadata and scale
A lightweight FastAPI service can host official bot adapters and the outbound-instance routing end-
point. Bot tokens, signing secrets and service credentials live in server secret storage. Store minimal
routing/binding metadata and deduplication/expiry records, not provider credentials or full task history.
Bound per-user queues, event sizes, connection count and rate; apply fair scheduling and backpressure.
Optional PostgreSQL stores durable binding metadata and Redis may help ephemeral routing/coordina-
tion where justified. A single-instance relay can operate without distributed coordination. Self-hosted
mode uses user-owned bot credentials and the same adapter/host contract; it is an expert alternative,
not required for normal official pairing.
21.6.1 Acceptance conditions
• Pairing is one-click/code based without user bot registration; wrong or expired code cannot bind.
• Remote command routes only to selected live host and authorized identity; no incoming port on
user machine.
• Duplicated provider delivery never creates duplicate run; offline host returns unavailable/expired
outcome.
• Revoked binding or unauthorized group/channel cannot start tasks or approve actions.
21.7 Compromised relay and bounded delivery
Treat official relay credentials as routing authority only. Host instance keypair enrolls via trusted
local pairing; single-use short-lived codes bind owner/instance/channel, authenticate outbound TLS
connection and rotate keys with revocation. Host validates binding version, authenticated envelope,
delivery ID, sequence/expiry and bounded replay ledger; relay signatures do not prove human intent after
compromise. Routine remote requests use dedicated restricted principal; deny arbitrary shell, sensitive
file access/export, account modification, destructive effects and privileged approvals without independent
host UI. Heartbeats candidate 30 s, reconnect exponential jitter 1-60 s, bounded outbound/inbound
Architecture & feature contract
53

![](dream_build_assets/image-bzusgarpzyzoengwpohmg.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
queues (candidate 64 items per instance, size/TTL caps), per-binding throttles and explicit offline
response. No offline task execution. Artifacts use scoped one-time expiring references, integrity digest
and explicit disclosure policy; never pass reusable auth secrets, model keys or OAuth tokens. Minimize
retained content and purge expired/revoked bindings, artifacts and messages. Self-hosted bots use
same contract and threat model.
CHAPTER 22
Telegram and Discord channel
implementations
22.1 Telegram Bot API adapter
The project registers the official Telegram bot once and protects its bot token. The hosted relay
receives updates through HTTPS webhook with provider secret-token validation and deduplicates by
update ID. A self-hosted single bot may use long polling getUpdates instead; polling and webhook
modes are mutually exclusive for one bot. Accept only authorized private chats and immutable sender
IDs by default; groups are not an implicit trust domain. Pairing can begin with /start or a bot deep
link carrying only an expiring pairing reference, never OAuth credentials.
Telegram operation
Runtime mapping
/start, /pair
Initiate pairing with expiring challenge; host confirmation re-
quired.
/run or private natural-
language message
Normalize objective; select paired instance and session; invoke
runtime.
/status, /cancel
Read authorized run state or request cancellation; report con-
firmed vs pending.
Inline callback buttons
Notification/request hint only; consequential authorization uses
independent trusted host UI.
Document upload / download
Resolve file ID via Bot API; validate size/type; transfer via
scoped artifact mechanism; no automatic execute.
Voice message
Retrieve bounded media after consent; use configured audio-
capable model/transcription adapter only when supported; oth-
erwise clear unsupported message.
Outbound result
sendMessage/document with safe content, rate control and
platform limits; split bounded text or provide approved artifact.
22.2 Discord application/bot adapter
The project registers the Discord application once. Use official application commands and supported
private/user-installed or bot DM interactions as permitted by Discord configuration. Verify signed
HTTP interaction requests (timestamp and Ed25519 signature over the raw request) where using
interaction webhooks, or authenticate the official Gateway connection for Gateway events. Do not
rely on privileged message-content access for the baseline; explicit slash commands and supported
private interaction contexts work without promising unrestricted channel monitoring. Use ephemer-
al/deferred replies or follow-up delivery as supported by Discord; long-running tasks return a prompt
acknowledgement and correlation/run ID rather than holding an interaction open indefinitely.
Architecture & feature contract
54

![](dream_build_assets/image-xxenhvicndhxdzennrom.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Discord operation
Runtime mapping
/pair / instance select
Show pairing action and host-confirmed immutable Discord user
identity.
/run or configured private
input
Receive objective and selected session/instance; reject unautho-
rized context.
/status /cancel
Query or cancel authorized run; return bounded progress and
terminal evidence.
Button interactions
Approval ID bound to exact user, channel, action and expiry;
verify interaction authenticity.
Attachments / audio files
Validate provider-hosted attachment references and access;
bounded retrieval and configured transcription capability.
Progress / result message
Respect rate limits and interaction follow-up lifetime; use autho-
rized private delivery, never public default.
Guild/server context
No implicit authority from membership, role or display name;
baseline private use; group actions require explicitly configured
scope.
22.3 Shared channel behavior
Receive authenti-
cated provider event
Normalize envelope
and deduplicate
Resolve authorized bind-
ing and live instance
Host validates remote
scope; start or resume run
Emit bounded status /
approval / final result
Relay sends to original
authorized destination
Architecture flow: Remote input and output path for both platforms
Commands are normalized into start, status, cancel, select model, select instance/session, file exchange
and approval-request/deny hints; independent authorization required for consequential effects. Natural-
language text is passed as a user objective, not parsed as raw shell. Files and voice messages are
sensitive user data: retrieve only after explicit request and policy, enforce provider size restrictions,
avoid forwarding unnecessarily to models, store with expiry and delete temporary files. Voice support
depends on a configured compatible model or transcription capability; no new mandatory speech
provider is introduced. A remote response may be too long for chat; truncate with explicit indication
and offer a scoped artifact or local inspector view. Delivery receipts distinguish provider accepted from
user read.
22.4 Independent approval and relay-compromise boundary
A bot callback is an untrusted request hint, never proof of consequential authorization. Final v1.0.0
baseline: independently authenticated local host UI (OS owner-authenticated local IPC) renders exact
preview from host state, not relay-controlled text. Host generates single-use random challenge bound
to owner, host ID, approval ID, action digest, policy/grant version and expiry; authenticated local UI
returns explicit decision and challenge; verify CAS and consume via journal. Remote may notify that
local confirmation is needed, but cannot substitute a chat yes or relay signature. Local-only fallback is
configurable as the required route for sensitive requests; if no trusted local UI is accessible, suspend or
deny rather than bypass.
Candidate mobile-independent approval (prototype required): enrolled device key/passkey and host-
authenticated approval interface not served or editable by relay. Pair using local trusted host challenge
and public-key fingerprint; host-signed canonical preview verified by independently trusted client,
device signs exact challenge/action/owner/host/expiry. Replay, changed preview, account, device
Architecture & feature contract
55

![](dream_build_assets/image-ckwtnjcdfynqjgwtnhrdn.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
or expired grant deny; revoke and rotate key with local confirmation. Evaluate passkey RP/origin,
direct authenticated interface reachability without inbound port, trusted display, recovery and key
lifecycle. No mandatory mobile app and no claim of secure remote approval until prototype proves
independence. A relay compromise can fabricate routine request text and suppress/alter notifications;
constrain routine remote tasks to narrow explicit owner policy, no sensitive export, arbitrary commands
or destructive effects. Sensitive reads, exports, account changes and consequential writes require
independent authorization. Telegram/Discord not end-to-end private; minimal output by default. Test
compromised relay, forged callback, modified preview, replay, wrong owner/host, stale account, offline
and revocation.
Host prepares exact preview
Relay sends notification only
Trusted local UI
reads host state
Owner confirms
bound challenge
Host verifies and
consumes once
Journal dispatch
and settlement
Independent authorization; relay never supplies approval authority.
CHAPTER 23
SDK, CLI, TUI, desktop and inspector
23.1 One runtime, multiple entry points
SDK / CLI / TUI / desk-
top / remote request
Trusted principal and
validated typed input
Runtime start, event stream
and approval callbacks
Policy / gateway /
tools / persistence
Typed result and
ordered events
Client renders state
and verified evidence
Architecture flow: All interfaces use the same runtime authority
The public Python SDK is the primary programmable interface. Applications create configured gateway,
policy, persistence and registry objects, define agents and run tasks through the engine. Public contracts
support typed asynchronous completion, event streaming, cancellation, approval resolution, connector
account selection and workflow execution. CLI/TUI and desktop interfaces are adapters over the same
API; no UI accesses persistence storage directly or calls privileged tools outside runtime. The optional
independent inspector reads authenticated service/runtime APIs; it is not required for core or remote
functionality.
23.2 Host runtime service and desktop selection
Persistent installation starts one owner-scoped runtime service; discover via protected instance metadata
containing endpoint, instance ID, protocol version and process identity, not raw credentials. OS
mutex/file lock and durable writer ownership prevent concurrent instances sharing the same local
database.
Use Unix domain socket with owner permissions on Linux/macOS, Windows named
pipe with ACL, or authenticated loopback IPC with random local secret held in protected storage.
Validate peer identity, handshake version, authorize every method; no unauthenticated localhost
API. CLI/TUI/desktop reconnect to instance and session/event cursor rather than spawning engines.
Embedded SDK explicitly owns lifecycle and separate state or attaches through same protocol.
Architecture & feature contract
56

![](dream_build_assets/image-dnhgzuevpbxrysthpidvi.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Start optional user service through supported OS mechanisms (launchd, Windows user service/task,
systemd user service); opt-in background operation survives desktop close. Shutdown stops admission,
drains/interrupts workers, checkpoints, preserves ambiguous effects, closes pools and releases ownership
lock. Reconnect after restart uses durable session and sequence, not duplicate run. Headless mode
uses same runtime without UI.
Compare Tauri/system webview against native toolkit or other lightweight UI using cold/warm startup,
idle/active process-tree memory, bundle size, accessibility, IPC security, distribution/signing and
OS/architecture support. Tauri is a candidate, not a finalized toolkit until benchmark evidence. No
mandatory Electron or permanently running Next.js server. Optional inspector may run only when
explicitly opened/configured; core does not import presentation dependencies.
23.3 Illustrative SDK surface
# Illustrative v1.0.0 contract; not a literal package import guarantee.
async with YantraRuntime(config) as runtime:
session = await runtime.sessions.create(principal=owner)
handle = await runtime.start(agent=definition,
principal=owner, session=session.id, objective="Review repository")
async for event in handle.events():
render_redacted(event)
result = await handle.result()
# Trusted application callback (not exposed as a model tool):
await runtime.resolve_approval(approval_id, principal=owner,
expected_digest=preview.digest, decision="approve")
23.4 Command and interface catalogue
Surface
Proposed commands / interactions
CLI lifecycle
yantra –version; yantra doctor; yantra quickstart; yantra run; yantra
status; yantra cancel.
Provider setup
yantra models list; configure provider, select route; yantra-smoke for
diagnostic checks; live tests explicit opt-in.
Agent and skill controls
Inspect agent definition, run pinned workflow; list/import/validate/re-
view skills; display declared tools and permissions.
Connect
yantra connect gmail / outlook / google-calendar / microsoft-
calendar; list accounts; select alias; disconnect; reauthorize.
Remote
yantra remote pair telegram / discord; list instances/bindings; revoke;
show online state.
Approvals / events
Review exact pending proposal, approve/deny, inspect run event
cursor; never pass approval secrets in command history.
TUI
Interactive provider/account selection, chat/run view, live event
stream, task tree, approvals, cancellation and diagnostics.
Desktop
Installable user-facing client sharing runtime; setup, sessions, agent
tasks, Connect and Remote pairing, inspector and approval views.
Inspector
Next.js/TypeScript/Tailwind: authenticated run timeline, task DAG,
tool outcomes, cost estimates, failure details and filtered export.
23.5 Interface security and usability
Configuration separates non-secret preferences and secret references; credentials are entered via trusted
prompt/browser and stored securely, not command-line flags or copied to logs. UI clearly displays
Architecture & feature contract
57

![](dream_build_assets/image-dlvuqgwwmlapgkzhksxie.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
active model, account, session, host and storage mode. Status labels distinguish queued, running,
waiting approval, completed, partial, cancelled and outcome unknown. For long runs use event cursor
reconnect and deduplication; stream deltas are not completion. Accessible controls and keyboard
navigation expose approval preview, denial, cancel and account revoke. An inspector endpoint binds
loopback by default in local mode; remote access requires authentication and TLS. Do not expose
admin panels merely because the relay is connected.
23.5.1 Acceptance conditions
• Equivalent SDK/CLI/TUI/desktop action follows identical policy/approval behavior.
• Offline quickstart performs deterministic model-tool-model cycle with no network.
• Doctor reports redacted configuration and capability readiness without triggering paid inference.
• UI reconnects by event cursor, preserves unknown outcomes and never exposes credentials or
unrestricted raw event payloads.
23.6 Local instance ownership, startup and update coordination
One persistent runtime per owner/workspace instance; acquire OS-enforced single-instance lock before
opening writer. Local discovery publishes versioned endpoint metadata with restrictive permissions,
not reusable credentials. Unix domain socket with owner permissions/peer credentials where available;
Windows named pipe ACL and peer identity; authenticated loopback only if platform requires, with
ephemeral protected token and no unauthenticated listener. Verify protocol major/schema version
before issuing commands; incompatible client must not create duplicate kernel. Embedded SDK
explicitly owns independent lifecycle and storage namespace. Startup validates config/migrations, vault
availability and integrity, then readiness; user consent required before installing background service.
Desktop close detaches client, not consented host service. Shutdown rejects admission, cancels/drains
bounded work, settles journal, closes leased workers/clients, flushes SQLite and releases lock. Updates
coordinate one owner, stop admission, verify signed artifact, backup/migrate, restart and health-check,
rollback only compatible state; unresolved effects reconcile. Reconnection uses cursor and session
ID, reauthorizes each read. Desktop candidate Tauri/system webview vs native alternatives must be
measured for footprint, startup, accessibility, signing and supported OS; no permanent Next.js server
or Electron commitment without evidence.
Architecture & feature contract
58

![](dream_build_assets/image-cfogkacanrluyoljndcoe.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
CHAPTER 24
Observability, diagnostics and evaluation
24.1 Events and operational telemetry
Runtime and adapter
emit typed events
Redact and classify
before serialization
Persist ordered events
where configured
Optional logs, traces
and metrics export
Inspector / CLI reads
authorized event cursor
Operator evaluates ev-
idence and failures
Architecture flow: Evidence flows independently of presentation
Every admission, state transition, route decision, model attempt, tool authorization, approval decision,
external attempt/outcome, checkpoint, recovery and terminal result produces a typed event with
run/task/invocation identifiers, timestamp, schema version and safe reason. Per-run sequence is
monotonic; different runs need no global causal ordering. Event payloads default to metadata and
digests rather than full model context, email body or tool arguments. Structured logs use correlation
IDs and redaction; traces connect runtime/gateway/worker/persistence spans without carrying secrets
or raw hidden reasoning. Optional OpenTelemetry exporters and Prometheus/Grafana metrics remain
disabled unless configured.
Metric / signal
Definition and caution
Run completion and partial
outcomes
Counts by terminal class and workload type; no conflation of
model final text with verified external success.
Model latency and errors
Observed request duration, provider error category, time to
first token where measurable; retain provider/model tags only
within cardinality budget.
Token and cost accounting
Reported usage, estimate source/currency/date, unknown
values and possible exposure; no invented exact billing.
Tool outcomes and approval
waits
Counts, duration, denial, timeout, unknown and approval
latency; no message bodies or recipient addresses in metrics.
Queue / worker health
Ready/running count, lease expiry, bounded backlog, heart-
beat age, worker errors.
Connector / relay health
Consent-required counts, throttle/errors, connection status
and delivery failures; no raw tokens/chat content.
Persistence
CAS conflicts, transaction latency, health, checkpoint/recov-
ery count; avoid high-cardinality resource IDs in metrics.
24.2 Evaluation architecture
Version suite, cases
and expected evidence
Freeze model/strate-
gy/skill/tool configuration
Run offline mock or explic-
itly approved live cases
Collect normalized out-
come, latency and cost
Score against declared
rubric and ground truth
Report uncertainty and
compare candidates
Architecture flow: Run reproducible evidence-based evaluation
Architecture & feature contract
59

![](dream_build_assets/image-bohibqxgdphymfrsvozpe.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
An evaluation case includes task input, allowed capabilities, tool fixtures, expected outcome or evaluator
rubric, budget, seed where meaningful and environment metadata. Deterministic mock tests exercise
contracts; live model evaluations require explicit user cost consent and provider/data permissions.
External writes use fixtures or authorized disposable test accounts, not a real mailbox/calendar by
default. Store candidate configuration digest, provider/model version where known, adapter version,
case version, outcomes, usage and repeat count. Evaluation separates success, quality, cost, latency,
recovery and safety metrics; a single score must state its weighting and limitations.
EvaluationCase { case_id, suite_version, input_ref, allowed_tools,
fixture_refs, success_criteria, scoring_rubric, budget, repeat_count }
EvaluationResult { case_id, config_digest, terminal_state, verified_success,
rubric_scores, latency, usage?, estimated_cost?, safety_violations,
recovery_outcome, evidence_refs, uncertainty_notes }
24.3 Evaluation admission and adaptation limits
Evaluation disabled by default; explicit suite, budget, scope and opt-in live inference. Queue as
deferrable scheduler workload; pause/defer under pressure without modifying production runs or
deadline semantics. Prefer deterministic validators, fixed mocks and statistical comparison over model
judges; model-based evaluation optional with explicit cost/token limits and separate credentials. Version
fixtures, strategy, seeds, provider deployment, metrics and evaluation environment. Hold out test cases,
record uncertainty and counterexamples; require reviewed activation and rollback, no autonomous
policy changes, permission expansion, runtime code modification or unreviewed dependencies.
24.4 Measurement validity
Use comparable inputs and budgets, held-out cases for strategy comparison and repeated runs when
models are stochastic. Report sample sizes and distributions; missing usage remains unknown. Human
or deterministic verification is preferred for objective effects; model-as-judge is labeled and calibrated
against independent criteria where possible. Never claim adaptive improvement solely because the
same model grades its own output. Monitor safety regressions independently; a strategy that improves
latency but violates policy cannot be accepted.
24.4.1 Acceptance conditions
• Trace/log export passes redaction tests; metrics do not expose tokens, message bodies or personally
identifying tags.
• Offline suite reproduces deterministic behavior; live suite cannot run without explicit opt-in.
• Evaluation captures unknown costs and verified outcomes separately; failed effects cannot be graded
as confirmed success.
24.5 Event streams, backpressure and resynchronization
Separate durable operational evidence from lossy presentation deltas. Journal commits authorization,
attempt, settlement and state events atomically; subscriber queues never block critical writer. Initial
candidate per subscriber: 128 events, max 32 KiB serialized event, 256 KiB aggregate token buffer,
coalesce deltas every 50 ms or 4 KiB, max 8 subscribers per owner. Enforce byte and count cap;
oversized payload becomes authorized artifact/reference or typed truncation. Slow consumers lose
transient deltas only, receive GAP(cursor) or disconnect and resync from authorized snapshot +
durable cursor. Durable event cursor monotonically advances per run; replay bounded pages, honor
retention and lineage, report cursor expired explicitly. On disconnect cancel subscriber and free buffers;
exporters independently bounded and redacted. No dropped authorization/receipt evidence. Test slow
CLI/TUI/remote, disconnected clients, oversized stream, concurrent subscribers, invalid cursors and
cancellation; verify queue bounds and no execution stall.
Architecture & feature contract
60

![](dream_build_assets/image-cnkjopwktejcivsshtfkk.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
CHAPTER 25
Evidence-guided adaptation and learning
25.1 Controlled adaptation architecture
Collect consented evalua-
tion / outcome evidence
Propose bounded strat-
egy or skill candidate
Validate candidate against
fixed policy constraints
Compare on versioned
held-out evaluation cases
Human review and
explicit activation
Pin new version; moni-
tor and revert if needed
Architecture flow: Research and improvement without autonomous authority changes
Adaptation concerns the harness, not foundation-model weight training. The permitted targets are
model routing, context selection, recovery/replanning strategy, workflow execution choices and reusable
skill candidates. All strategies are versioned and configurable; runtime policy, account grants, isolation,
approvals and safety constraints remain fixed authority boundaries. Adaptation is opt-in, bounded by
evaluation budgets and data policy. A candidate is not activated merely because an agent proposes it.
Adaptation target
Evidence and allowed change
Guardrail
Model routing
Task-class outcome, latency, cost and
reliability metrics; update approved
ranking weights or preferences.
Hard capability, privacy and
budget filter unchanged.
Context compiler
Retrieval relevance, task quality and
token use; adjust selection weight-
s/trimming strategy.
Mandatory instructions and
trust labels never removed.
Failure recovery
Classified errors and recovery success;
adjust bounded retry/replan choice.
No blind side-effect replay; no
higher limits without consent.
Workflow optimization
Graph performance and verified out-
put; propose alternative ordering/par-
allelism or role assignment.
Validate dependency graph,
child allocations and exact ex-
ternal effects.
Skill acquisition
Repeated successful procedures; draft
versioned instruction/resource pack-
age.
Quarantine, permission review,
tests, explicit activation.
25.2 Evidence, candidate lifecycle and rollback
Record only consented and provider-permitted task evidence and minimal outcome features; isolate
evaluation data by owner and respect retention. Exclude Google Workspace data and Google Technical
Information from evaluation dataset construction, adaptation evidence and training.
Candidate
creation identifies baseline, changed parameters, evidence set, reason and expected evaluation. Freeze
candidate and compare against baseline on versioned cases; assess safety failures, outcome quality and
resource costs. Review requires reproducible results and an explicit activation decision. A rollback
changes the selected configuration version for new runs; active runs keep their pinned strategy unless
an authorized cancellation/restart occurs. No automatic modification of runtime source, policy or
production configuration is implied. No claim of general self-improvement is made without evidence.
25.2.1 Acceptance conditions
• Candidate with higher score but policy violation is rejected.
Architecture & feature contract
61

![](dream_build_assets/image-bogzzuafmvbxkxaphxmsm.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
• Adaptation can be disabled; deterministic routes and context strategies still function.
• Activation and rollback are versioned/audited; live runs retain pinned settings.
• Learning cannot use disallowed private connector content, create executable skills or escalate tool
grants.
CHAPTER 26
Distributed workers and deployment
topologies
26.1 Supported deployment configurations
Topology
Components and behavior
Local minimal
Python runtime, CLI/SDK, default SQLite or explicitly
ephemeral memory, selected mock/local/cloud model. No manda-
tory external database or relay.
Local personal host
Runtime plus optional TUI/desktop, OS keyring, Connect and
optional outbound Remote. Host awake and connected for phone
access.
Durable single instance
Runtime with default SQLite, or optional remote persistence ser-
vice for greater concurrency; optional inspector and connectors;
backups.
Server / VPS
Runtime as a service/container, durable store if selected, out-
bound Remote; use protected server credential vault; no assump-
tion of desktop UI capability.
Distributed
Coordinator with optional worker processes/hosts, durable task
leases and fencing, PostgreSQL authoritative; Redis only if coor-
dination needs justify it.
Official hosted convenience
services
Relay and optional OAuth broker, HTTPS ingress, bot secrets
and minimal metadata; not required by offline core.
26.2 Distributed task coordination
Coordinator validates
ready task and allocation
Persist claim with ex-
piry and fencing token
Worker accepts scoped
immutable task envelope
Heartbeat; run permit-
ted tool/model actions
Return typed result with
active fencing token
CAS settle result; re-
lease unused allocation
Architecture flow: Claim, execute and settle a leased task
A worker is a configured execution environment with identity, capability manifest, resource limits
and authenticated connection. The coordinator assigns only compatible tasks with owner, definition
snapshot, policy, budget, deadline and minimum necessary context. Worker claims have lease expiry
and monotonically increasing fencing versions; stale workers cannot mutate authoritative run state.
Heartbeats renew leases within deadline. A lost lease stops new effects; if an external effect might
already have occurred, classify and reconcile before reassignment. Do not promise exactly-once effects
Architecture & feature contract
62

![](dream_build_assets/image-iigmwedjhncbepsiazpg.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
from distributed locking.
Credentials are resolved at the authorized execution boundary; avoid broadcasting tokens to workers.
If a tool requires local account access, schedule on an authorized host rather than moving credentials
indiscriminately. Child tasks and worker processes receive cancellation and finite allocation. PostgreSQL
is authoritative for durable coordination; Redis may provide transient queue/cache/coordination
assistance, but not substitute for fenced durable commits. Backpressure bounds queues and protects
host resources.
26.3 Network and infrastructure layout
Local runtime exposes only authenticated local control interfaces; official relay connection is outbound.
Optional PostgreSQL deployment places persistence service and database on a private network,
with TLS/authentication between runtime and service, database credentials restricted to the service.
Inspector accesses read/approval APIs rather than direct SQL. Optional relay/broker uses HTTPS
public ingress, separate service credentials, rate limits and secret storage. Never expose PostgreSQL,
Redis, worker control sockets or unrestricted admin endpoints to the public internet. Docker Compose
can describe selected services; actual sandbox controls are separate. Oracle Cloud is a possible host,
not a guaranteed free-capacity or availability commitment.
26.4 Configuration and operations
runtime:
storage: sqlite
# memory or postgres_service
max_parallel_tasks: auto
# bounded explicit override allowed
resource_limits: auto
# effective host/container constraints
max_delegation_depth: 2
network_policy: default_deny
providers:
- id: chosen-provider
credential_ref: vault://provider/chosen
connect:
mode: official_native
accounts: []
# populated by authorized connection
remote:
enabled: false
mode: official_relay
# or self_hosted
telemetry:
export_enabled: false
Configuration examples are illustrative values, not universal limits. Validate all budgets and resource
constraints at startup; resolve secret references lazily. Provide health/readiness, graceful shutdown,
bounded reconnect and structured diagnostics. Update compatible versions through verified artifacts,
run migrations under service authority, back up and test restore. For running tasks, shutdown stops
admission, propagates cancellation, records safe boundaries and reports unresolved effects. No remote
service guarantees a sleeping laptop can execute.
26.4.1 Acceptance conditions
• Offline mode starts with embedded SQLite without network services; remote PostgreSQL requires
authenticated persistence.
• Distributed stale lease cannot commit; worker loss with in-flight external write becomes ambiguous,
not blindly replayed.
• Host exposes no inbound port for official bot access; private services are not publicly accessible.
• Graceful shutdown and restore preserve safe state, policy and event evidence.
Architecture & feature contract
63

![](dream_build_assets/image-dnfyyzrsahwjbuyaayede.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
26.5 Fencing, configuration precedence and vaults
Trusted worker enrollment uses owner-approved identity, rotating scoped credentials, verified capabilities
and lease. Task envelope contains owner, run/task, allowed tools, resource reservation, deadline, policy
epoch, artifact refs and monotonically increasing fence. Central coordinator validates live lease and
fence at effect authorization and claim redemption; stale worker cannot obtain new consequential
dispatch or commit authoritative state. In-flight external request cannot be revoked by database fence;
record unknown and reconcile before reassigning. Workers receive only narrowly required credential
capability, not shared vault; artifact transfer uses scoped expiry/hash and lineage. PostgreSQL optional
for shared durable coordinator; Redis not mandatory. Test stale worker, split lease, network partition,
duplicate claim, unknown external request and cleanup.
Preference precedence low to high: built-in defaults -> host detection -> environment settings -> owner
-> agent -> workflow -> task -> explicit override. Validate schema/types at activation; unknown
keys reject or explicit migration. Non-overridable constraints are intersections: product draft-only
rule, provider policy, OS capabilities, owner policy, grant/scope, parent budget, resource ceiling and
live revocation. Higher preference cannot expand authority. Config reload atomically creates epoch,
validates before publish, preserves immutable run preferences but immediately applies tightened
safety constraints. Secrets are references, never ordinary config values. macOS Keychain; Windows
Credential Manager/DPAPI-protected store; Linux Secret Service/keyring when available; headless
Linux protected secret manager or encrypted vault unlocked by explicit owner secret; containers read-
only mounted secrets/approved external vault; distributed per-worker scoped credentials. If protected
storage unavailable, fail closed or explicitly ephemeral in-memory credentials with no persistence;
never plaintext fallback. Do not pass secrets in command-line args, log/env dumps, model context
or diagnostics. Rotation revokes old grant and cached sessions; backup excludes raw credentials,
documents reauthorization/recovery.
CHAPTER 27
End-to-end security, privacy and failure
model
27.1 Threat model and residual risk
Threat
Primary controls
Residual / explicit limitation
Prompt injection via
email, page, skill or
tool output
Trust labels, separate policy, exact
authorization, data minimization,
approval.
Model can still produce misleading
content; verify outcomes.
Credential exposure
Protected vault, scoped references,
TLS, redaction, rotation, no raw to-
ken DB/log/prompt/chat.
Compromised host/admin or
provider can still expose data.
Host escape / unsafe
code
Real isolation when required, least
privilege, egress limits, no privileged
socket, resource bounds.
Subprocess/container alone not
complete sandbox; platform-
dependent isolation.
SSRF / DNS rebind-
ing
Canonicalization, DNS/IP checks at
connect and redirects, egress enforce-
ment.
Browser subresources need en-
forced network boundary.
Cross-owner data
access
Auth-derived owner, query filters,
scoped artifact/search/cache, nega-
tive tests.
Misconfigured shared infrastruc-
ture must be treated as risk.
Architecture & feature contract
64

![](dream_build_assets/image-cdfenqxnxrfvhvwlmxsav.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Threat
Primary controls
Residual / explicit limitation
Approval replay /
race
Immutable digest, single-use con-
sumption, expiry, CAS/fencing,
recheck revocation.
External action may occur before
cancellation is observed.
Bot hijack / stolen
pairing
Official signatures, private chat, im-
mutable IDs, rate limits, host confir-
mation and revoke.
Compromised chat account can re-
quest permitted actions; sensitive
actions local-confirmable.
OAuth consent abuse
Official registrations, state/PKCE,
minimum scopes, exact callback, se-
cure refresh and disconnect.
Tenant/provider policy can deny
access; Google assessment obliga-
tions may apply.
Data exfiltration
Context minimization, account and
destination scopes, model/relay dis-
closure policy, preview.
Third-party model/chat data han-
dling is not under full local con-
trol.
Supply-chain compro-
mise
Pinned dependencies, digest verifica-
tion, reviewed skills/plugins, depen-
dency scanning, release checks.
No absolute guarantee against
malicious dependencies.
Denial of service /
budget abuse
Finite deadlines/quotas, bounded
queue and payload, retry limits,
rate/backpressure.
Provider billing may exceed local
estimates for ambiguous requests.
27.2 Authorization decision points
• Admission: establish principal, owner, instance, agent version, task budget and allowed policy.
• Model request: check route capability, disclosure policy, endpoint, credentials and remaining budget.
• Tool proposal: validate name/schema, exact account/resource scope, side-effect class and isolation.
• Approval: bind trusted identity, preview digest, run/execution IDs and expiry; one-time consume.
• Dispatch: recheck all mutable permissions, file digests, versions and deadline; deny if stale.
• Result: validate and classify evidence, redact output and apply retention/disclosure before provider,
UI or relay.
• Recovery: revalidate principal, policy and grant; reconcile ambiguous effects and create linked
attempt.
27.3 Secrets and data handling
Classify data as public, user-private, sensitive and credential material. Credential material includes
model API keys, OAuth tokens, bot tokens, pairing/session secrets and dispatch claims. It never enters
model context, ordinary DB rows, user-readable logs or chat messages. User-private and sensitive
content is disclosed only under an explicit provider/service policy and necessary purpose. Redact
before persistence or telemetry; use minimum retention and owner-scoped artifact access. Encrypt
transport and protected storage/backups, support credential rotation and revoke. A privacy policy
must describe actual data flows, including official relay and optional broker. Chat platforms are not
end-to-end encrypted secret channels; users should not send passwords, API keys or full restricted mail
contents through them.
27.4 Failure handling and security acceptance
Fail closed at authorization, isolation, credential, account identity and durable effect-recording bound-
aries. A provider unavailable state is not permission to route to a different service without policy.
Architecture & feature contract
65

![](dream_build_assets/image-dondigelhjduoskzmaaye.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Unknown outcomes are first-class; external writes do not get automatic retries unless idempoten-
cy/reconciliation makes them safe. Security testing covers malformed input, replay, stale approval,
cross-owner isolation, malicious skill import, egress, vault redaction, untrusted email/browser injection
and cancellation races. Independent review of actual deployment boundaries and provider data-handling
requirements is necessary; a design specification is not a security certification.
27.5 Cross-cutting hardening threat register
Threat
Required control and residual risk
Email delivery bypass
Hard policy and registry deny, scoped network/credentials, no
arbitrary shell/browser send; unconfined third-party code outside
controlled boundary residual.
Relay compromise
Independent host confirmation for high-risk effects; routine princi-
pal narrowly scoped; relay can still suppress/alter messages.
Nested deadlock / resource
starvation
Release execution slot on wait; atomic vector reservation, fair
queues, emergency capacity; OS pressure can still force rejection.
Stale approval / effect re-
play
Exact digest, epoch, one-use claim, fence and journal; in-flight
external call may still be unknown.
Lineage loss / revoked data
restored
Purpose/destination intersection, tombstone and derived deletion,
quarantine backup; immutable copies outside control residual.
Concurrent workspace mu-
tation
Expected digest, scoped lease, safe path resolution, atomic re-
placement, explicit conflict; external editor race residual.
MCP server-originated esca-
lation
Version-pinned schema, bounded sampling/elicitation, audience
and trusted UI; untrusted server remains data source.
Disk exhaustion / WAL
growth
Actual reserve, bounded writer, fail closed and reconciliation;
unrelated processes can exhaust volume.
Supply-chain compromise
Pinned dependencies, signatures/SBOM, review, verified update;
signer or upstream compromise residual.
Browser SSRF / approval
drift
Egress enforcement for all subresources, target revalidation, no
delivery automation; unsupported isolation denies.
Architecture & feature contract
66

![](dream_build_assets/image-cmmkbpwbrdwgdzraezmny.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
CHAPTER 28
Integrated reference execution scenarios
28.1 Scenario A: local coding and verification
User grants read-
/write/test workspace scope
Root compiles objective
and proposes task DAG
Specialists inspect and
create bounded patch
Run approved tests in
isolated environment
Review diff, test receipts
and failure evidence
Return artifact / prepare
approved external change
Architecture flow: Repository task across planning, tools and verification
The root agent receives a repository review objective and an explicitly selected workspace. It creates
bounded read, implementation and verification child tasks; the router chooses capability-compatible
models from allowed candidates. Tools read selected files, produce a diff, apply scoped changes and
run approved test commands. A failure observation triggers bounded rework; the verifier checks actual
exit codes, test output and changed files. The final response includes evidence refs, partial status if
tests fail and a proposed pull request only if a configured GitHub tool exists and the user approves the
external action. No model-generated assertion substitutes for the test result.
28.2 Scenario B: phone-based email and calendar assistant
A Telegram or Discord user asks to schedule a meeting and prepare a reply. The host validates the
remote request and selects authorized mailbox and calendar. The relay is an untrusted transport;
sensitive mailbox disclosure and consequential calendar effects require independent confirmation. The
trusted preview shows timezone, attendees and notification behavior. After the calendar effect is
confirmed, the runtime composes and optionally saves the reply draft under its bounded grant. It
returns the exact event outcome and a draft reference or local-only preview. The user opens the
provider mail UI and manually sends; no agent action completes delivery. If the host goes offline, the
relay cannot execute or settle the task.
Phone request,
minimal content
Host reads selected account
Independent event
authorization
Journal and con-
firm calendar event
Prepare and jour-
nal reply draft
Report draft out-
come; manual send
Remote calendar and draft orchestration; separate authorization and receipts.
28.3 Scenario C: scheduled workflow and recovery
Owner pins workflow
and recurrence / budget
Scheduler claims
occurrence once
Runtime executes au-
thorized task graph
Worker / provider in-
terruption occurs
Checkpoint and recon-
cile in-flight attempts
Resume linked attempt
or report partial outcome
Architecture & feature contract
67

![](dream_build_assets/image-izyzhlhmmbmqzyambuhm.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Architecture flow: Durable recurrence and interruption handling
A user configures a recurring email summary with a chosen mailbox, time zone and authorized private
notification destination. The scheduler claims the occurrence with a unique key, reads scoped mail and
compiles a minimized summary under allowed provider policy. Notification content is approved by
the owner configuration and limited to the paired chat. A crash after external notification acceptance
records uncertain delivery and is reconciled before repeating. Disabling schedule stops future admissions;
missed occurrences obey configured bounded catch-up. When host is asleep in local mode, no claim of
scheduled execution is made.
28.4 Scenario D: evaluated strategy and skill reuse
A developer runs a versioned benchmark comparing fixed model routing and an adaptive strategy. Mock
fixtures verify loop and tool behavior; opt-in live cases measure task quality, latency and estimated cost.
The evaluator records data provenance, sample count, uncertainty and safety outcomes. A candidate
strategy is reviewed and explicitly selected for new runs. A successful repeated procedure can be
packaged as a skill candidate; manifest validation, permission review and evaluation precede activation.
The operator can revert to the pinned baseline without changing the security policy or active run
snapshots.
CHAPTER 29
Release contract and verification matrix
29.1 Distribution, compatibility and installation
Version 1.0.0 defines the public SDK, CLI and serialized contract compatibility baseline. Build signed or
otherwise provenance-verifiable wheel/sdist artifacts with Hatchling and reproducible locked dependency
environment. Verify archive contents, license inclusion, version metadata, hashes and clean installation
outside the source checkout. Provide release artifacts, documentation, explicit supported OS/Python
matrix and platform-specific desktop builds only where verified. Core targets Ubuntu/Linux, macOS
and Windows with supported Python 3.12, 3.13 and 3.14 configurations; isolation, browser and desktop
capabilities are documented separately by actual platform support. Install and run without mandatory
Docker, DB or cloud account. Optional services have independently versioned configuration, migration
and deployment instructions.
# Illustrative distribution UX for the specified release
# Install verified wheel from official distribution source:
uv tool install /path/to/yantra-1.0.0-py3-none-any.whl
# Or install the verified distribution using documented package index.
yantra --version
yantra doctor
yantra quickstart
# Configure chosen provider / accounts only when needed.
29.2 Cross-platform capability matrix
Target one distribution across supported Python 3.12–3.14 combinations; exact OS versions and binary
wheels are released only after dependency and clean-install verification. The following are target test
environments, not measured compatibility or product tiers.
Architecture & feature contract
68

![](dream_build_assets/image-chukiwelvtvhdclyumzes.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Environment
Core / storage /
provider
Desktop / browser /
computer
Isolation / infer-
ence
macOS arm64
Core, SQLite, remote
PostgreSQL; provider
API tests
System webview candi-
date; browser if installed;
Accessibility/Screen
Recording permissions
Verified VM/native
boundary; local infer-
ence optional
macOS x86-64
Same where supported
OS/Python wheels exist
Verify webview/browser
binaries; UI permissions
Verify virtualization
and dependencies; op-
tional inference
Windows x86-64
Core, SQLite, remote
PostgreSQL; provider
API tests
WebView candidate;
browser; interactive desk-
top/session permissions
Restricted to-
ken/Job/VM evidence;
optional inference
Windows ARM64
Dependency/wheel and
interpreter gate
Verify native/web-
view/browser support;
no universal UI claim
Verified ARM-
compatible isolation
and inference only
Linux x86-64
Core, SQLite, remote
PostgreSQL; provider
API tests
Webview/browser op-
tional; X11/Wayland per-
mission differences
cgroup / namespaces
/ LSM or VM verified;
optional inference
Linux ARM64
Core and wheel/native
dependency gate
Optional browser/web-
view binaries; supported
desktop only
Verify ARM controls;
optional inference
Headless / con-
strained VM
Same core; storage and
providers as configured
No desktop control with-
out supported interactive
session; headless browser
conditional
Probe actual ker-
nel/hypervisor limits;
no sandbox fallback
29.3 Performance acceptance targets and measurement
These are initial engineering targets, not achieved results or hardware requirements. Benchmark
environments span 2, 4, 8, 16 and 24+ GB RAM where OS itself runs appropriately, dual-core
and higher core counts, physical and constrained VM/container environments. Use same version,
config, fixture digest and instrumentation; record OS/build, architecture, Python, disk type, CPU
count/quota, RAM/pressure, background workload and enabled dependencies. Run repeated trials,
report median/p95 and worst observed, raw samples and failure counts. Report core process, process
tree and external inference/worker workloads separately; do not hide child consumption.
Metric
Initial target
Measurement protocol
Idle core memory
<100 MB
After warm-up, five-minute idle sample; RSS on
Linux/macOS, working set on Windows; also
report PSS/private where available.
Active single-agent core
<250 MB
Deterministic mock model/tool task, sam-
ple peak and steady state; separate work-
er/browser/inference.
Idle CPU
<1% of one logical
CPU
CPU-time delta divided by wall time over five
minutes; multiply by 100; not host-wide per-
centage.
Warm CLI startup
<1 second
Existing host and local IPC, command to valid
response; repeated fresh client invocations.
Cold core startup
<3 seconds
No runtime process; launch to readiness includ-
ing SQLite open and config; report migrations
separately.
Architecture & feature contract
69

![](dream_build_assets/image-ceqdhqqlvroafqkssrezw.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Metric
Initial target
Measurement protocol
Mandatory GPU / exter-
nal DB / container
Zero each
Clean offline install, SQLite, deterministic mock
workflow; no external service or GPU depen-
dency.
• Test idle and single-agent, sequential versus parallel multi-agent DAG with same outcome, large
history/skill index, keyword retrieval and database growth; include storage queue latency and WAL
size.
• Test remote connection/reconnect and duplicate callbacks, browser activation/idle cleanup, scheduled
occurrences and DST/catch-up, interrupted external effect reconciliation and process restart.
• Stress memory/CPU/disk/network and process limits, competing host apps, cancellation/cleanup,
bounded queues, long-running leak detection (record duration and resource slope), clean installation
and unsupported capabilities. Verify no policy downgrade, data loss or repeated external effect.
• Report startup and active/idle measurements with child processes, optional exporters, browser,
SQLite and local inference separately. Targets may be revised only from reproducible evidence with
rationale; no fabricated results.
29.4 Verification by feature family
Feature IDs
Required verification evidence
F01 Core
Deterministic model-tool-model completion, bounded loops, state
transitions, event order, cancellation and partial results.
F02 Gateway
Mocked contract suite per adapter, stream validation, capabil-
ity and error cases; explicit opt-in live evidence per supported
model/account.
F03 Routing / F04 Context
Hard constraints, reproducible route decisions, token trimming,
injection resistance, provenance and no cross-owner retrieval.
F05 Tools / F06 Isolation
Exact-scope policy, single-use approval, direct-dispatch denial,
path/egress tests, real isolation per advertised environment.
F07 Skills / F13 MCP
Manifest/import negative cases, immutable resolution, no per-
mission escalation, schema/version/disconnect handling.
F08 Storage / F09 Recovery
Shared adapter contract tests; SQLite WAL, migrations, back-
up/restore, queue backpressure; CAS, effect journal and continu-
ation; distributed lease evidence only on capable backend.
F10 Memory
Working/episodic/semantic/procedural handling, keyword/vector
separation, opt-in retention, deletion and provenance.
F11 Workflow / F12 Multi-
agent
DAG validation, bounded delegation, host resource admission,
serial/parallel equivalence, DST and unique occurrences, stale
results and bounded catch-up.
F13 Connect
Official OAuth account selection; separate personal/work bind-
ings; refresh/revoke; Gmail/Outlook read and draft-only targets
with MCP capability gates, manual draft path and explicit gaps;
calendar availability/mutations, provider elicitation and exact
effect tests.
F14 Remote
Official pairing on both platforms, signature/dedup verification,
private scopes, outbound host connectivity, offline behavior,
files/voice capability, cancel/status and approval replay tests.
F15 Interfaces
SDK, CLI, TUI and desktop parity; optional inspector auth,
event cursor and redaction; installation and quickstart.
Architecture & feature contract
70

![](dream_build_assets/image-dnwbmeikggweiainhdwtc.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Feature IDs
Required verification evidence
F16 Operations
Ordered evidence, trace correlation, redaction, bounded metrics,
diagnostics and health checks.
F17 Evaluation / F18 Adap-
tation
Reproducible cases, metrics, unknown usage, candidate compari-
son, policy regression rejection, explicit activation/rollback.
F19 Distribution
Wheel/sdist, clean installs, reproducibility/hash/license checks,
verified desktop artifacts and cross-platform tests; documenta-
tion and security policy.
F20 Distributed
Lease/fencing, stale writer rejection, task scope, cancellation,
worker loss/reconciliation and queue backpressure.
29.5 Verification levels and acceptance rules
Unit tests validate schemas and state/policy logic. Property tests exercise invariants across generated
malformed inputs, races and budgets. Contract tests use mocked provider transports and adapters.
Integration tests exercise actual persistence, worker isolation, connector protocol fixtures and relay
authentication. End-to-end tests use deterministic mocks and authorized disposable external accounts;
live calls and writes are explicit opt-in. Platform tests verify advertised host features on the actual
OS/Python combination. Security and privacy review includes dependency auditing, redaction, threat
model, provider OAuth approval and actual deployment constraints. Publish precise evidence with
artifact digest, commit, platform, configuration and test scope; never equate a mocked transport pass
with universal live provider support.
29.6 Public release quality invariants
• All required product capabilities have explicit contracts, security boundaries, failure semantics and
documented verification evidence.
• Any optional service or provider capability that is unavailable fails clearly without breaking the
offline core.
• Official Google/Microsoft connection works without user cloud registrations only after required
provider approval and supported account consent.
• Official Telegram/Discord pairing does not require user bot registration; remote execution depends
on live host and verified binding.
• Every consequential effect is authorized independently and reported with confirmed evidence or
explicit uncertainty.
• No claims of guaranteed hard cost ceilings, universal sandbox support, always-online laptops,
exactly-once external effects, universal provider feature parity or automatic correctness.
29.7 Extended benchmark protocol and proposed thresholds
All values below are initial acceptance candidates, not measured claims. Use fixed repository commit,
lockfile, config, OS/build/arch and fixture digest. At least 10 cold/warm trials; 5-minute warmed idle,
30-minute active/multi-agent and 24-hour soak; sample core RSS/working set and complete process tree
every second, report PSS/private bytes where supported, CPU-time delta, disk/WAL bytes, external
inference/worker separately. Record median/p95/worst, failures, raw samples and instrumentation
overhead. Use deterministic mock model and fixture tools; actual external model/network latency
reported separately. Test 2/4/8/16/24+ GB hosts where OS operates, dual-core and higher, competing
load and constrained VM/container. Resource-dependent unsupported worker capability is explicit,
not a product tier.
Architecture & feature contract
71

![](dream_build_assets/image-bajmqxofqqzhqrpjtpwbh.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Metric
Initial candidate threshold
Fixture / measurement
Remote-connected idle
<150 MB core+remote; <2% logi-
cal CPU
Connected mock relay, 5 min; no
browser or desktop
Desktop tree
<300 MB idle total
Host + webview/helper processes, 5
min; compare toolkits
Browser worker
<500 MB incremental tree for one
simple page
One context/tab; report heavier
pages separately, idle exit within
150 s
Multi-agent
<350 MB core for four logical
agents, sequential on constrained
host
Same deterministic DAG with
concurrency one and parallel;
peak/steady state
Event loop delay
p95 <50 ms, worst <500 ms under
bounded mock load
Timer drift sampler independent of
provider latency
Cancellation
p95 <500 ms local task acknowl-
edgment; worker cleanup <5 s
where supported
Interrupt model/tool/child waits;
report ambiguous external effects
separately
Recovery
p95 <5 s local safe-checkpoint re-
sume
1k event fixture; external reconcilia-
tion excluded/reported separately
Queue admission
p95 <100 ms feasible mock admis-
sion
Measure queue decision not re-
source wait; 100 tasks
SQLite commit
p95 <50 ms ordinary, <150 ms
critical on reference SSD
FULL durable writer, concurrent
bounded readers; HDD separately
WAL / disk growth
WAL <64 MiB steady test; disk
within configured retention + mea-
sured overhead
10k events, bounded artifact fixture,
checkpoint and prune
Soak / leak
<10% sustained idle memory drift
after cleanup; zero leaked worker
leases
24 h mixed deterministic workload;
compare baseline after warmup
Pressure recovery
Resume feasible work within 30 s
of safe headroom; no blind effect
retry
Inject CPU/RAM/disk contention,
clear pressure; verify hysteresis
Install footprint
<200 MB core environment exclud-
ing Python/OS; report optional
components
Clean install measured bytes;
browser/desktop/local model sepa-
rately
Optional overhead
Measure each dependency; idle
disabled overhead near zero (<10
MB incremental core target)
Compare identical fixture en-
abled/disabled, report full process
tree
Retain initial core targets: idle <100 MB, active single agent <250 MB, idle CPU <1% one logical CPU,
warm CLI <1 s, cold core <3 s, mandatory GPU/external DB/containers zero. Evaluate thresholds on
real evidence and revise with ADR where infeasible; no fabricated results. Test disk reserve failure,
child join at concurrency one, revoked data backup restore, stale approval, relay compromise, event
queue overload, clean installation and cross-platform isolation.
29.8 Supply-chain and distribution acceptance
One versioned product and SDK across platform-specific artifacts. Pin dependency lockfiles and
integrity hashes; verify signed provenance where available, scan vulnerabilities, generate SBOM (SPDX
or CycloneDX candidate), license inventory and release checksums. Build reproducibly where feasible;
record build environment, exact commit, build inputs and non-reproducible elements. Sign artifacts with
protected release keys; platform-native signing/notarization where required, verify signatures/checksums
before install/update. Never auto-execute downloaded extension or update without verified trust and
Architecture & feature contract
72

![](dream_build_assets/image-qguhbsncabdbmmqjrpfq.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
consent policy. Update coordinates host stop, migration/backup, health check and compatible rollback;
repair verifies files and preserves user data, uninstall explicitly offers retention/deletion choices and
revokes service registrations. Publish supported OS/architecture matrix only after clean install, test and
dependency evidence. Security disclosure private contact, severity triage, patch/revoke compromised
keys, advisory and signed remediation; track residual risk. No production or benchmark claims without
evidence.
29.9 Internal implementation dependency order
The internal engineering sequence is: (1) typed contracts and invariants; (2) core and resource
scheduler; (3) gateway/routing; (4) authorization and tools; (5) SQLite and durable recovery; (6)
context, memory and skills; (7) workflows and multi-agent; (8) MCP and account integrations; (9)
remote; (10) interfaces/desktop; (11) evaluation/adaptation; (12) distributed; (13) security, performance
and release verification. This is dependency order, not separate editions or a progress report. Prototype
uncertain isolation, independent approval, desktop toolkit, persistence alternatives, provider protocol
and quotas before freezing decisions.
CHAPTER A
Design references and external dependency
notes
The architecture is grounded in the canonical YANTRA repository and the project-level dream-build
decisions. This specification resolves interfaces where the earlier design left choices open by proposing
implementable contracts; it does not claim external approval, live provider compatibility or completed
implementation. API permission classifications, supported account types, platform policies, rate limits
and application verification requirements can change. Recheck official provider documentation when
configuring and distributing the official applications.
A.1 Canonical project design references
YANTRA README
https://github.com/Rishit1769/Yantra/blob/eff3c0818811da1053b565ce7fdcae46fce66d7a/README.
md
System design
https://github.com/Rishit1769/Yantra/blob/eff3c0818811da1053b565ce7fdcae46fce66d7a/docs/
architecture/system-design.md
Runtime kernel
https://github.com/Rishit1769/Yantra/blob/eff3c0818811da1053b565ce7fdcae46fce66d7a/docs/
architecture/runtime-kernel.md
Model gateway
https://github.com/Rishit1769/Yantra/blob/eff3c0818811da1053b565ce7fdcae46fce66d7a/docs/
architecture/model-gateway.md
Skill engine
https://github.com/Rishit1769/Yantra/blob/eff3c0818811da1053b565ce7fdcae46fce66d7a/docs/
architecture/skill-engine.md
Architecture & feature contract
73

![](dream_build_assets/image-degbojumltsnranythpfv.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Persistence architecture
https://github.com/Rishit1769/Yantra/blob/eff3c0818811da1053b565ce7fdcae46fce66d7a/docs/
architecture/persistence-architecture.md
Threat model
https://github.com/Rishit1769/Yantra/blob/eff3c0818811da1053b565ce7fdcae46fce66d7a/docs/
security/threat-model.md
A.2 Official provider reference links
Google Gmail API scopes
https://developers.google.com/workspace/gmail/api/auth/scopes
Google OAuth consent and verification
https://developers.google.com/workspace/guides/configure-oauth-consent
Google restricted scope verification
https://developers.google.com/identity/protocols/oauth2/production-readiness/
restricted-scope-verification
Google Workspace user data policy
https://developers.google.com/workspace/workspace-api-user-data-developer-policy
Google OAuth server-side Gmail authorization
https://developers.google.com/workspace/gmail/api/auth/web-server
Google Calendar API reference
https://developers.google.com/workspace/calendar/api/v3/reference
Microsoft Graph permissions reference
https://learn.microsoft.com/en-us/graph/permissions-reference
Microsoft identity platform auth flows
https://learn.microsoft.com/en-us/entra/identity-platform/msal-authentication-flows
Microsoft identity platform consent
https://learn.microsoft.com/en-us/entra/identity-platform/consent-types-developer
Telegram Bot API
https://core.telegram.org/bots/api
Telegram webhook guide
https://core.telegram.org/bots/webhooks
Discord application commands
https://docs.discord.com/developers/docs/interactions/slash-commands
Discord interactions
https://docs.discord.com/developers/interactions/receiving-and-responding
MCP specification
https://modelcontextprotocol.io/specification
Architecture & feature contract
74

![](dream_build_assets/image-ciresxghoiaypoqsuwopx.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
A.3 Additional official references (reviewed 26 November 2026)
https://developers.google.com/workspace/release-notes
https://developers.google.com/workspace/guides/quota-usage-tiers
https://developers.google.com/workspace/guides/configure-mcp-servers
https://developers.google.com/workspace/gmail/api/reference/mcp
https://developers.google.com/workspace/calendar/api/guides/configure-mcp-server
https://developers.google.com/workspace/guides/mcp-elicitation
https://learn.microsoft.com/en-us/graph/api/user-post-messages?view=graph-rest-1.0
https://learn.microsoft.com/en-us/graph/permissions-reference
https://workspace.google.com/terms/ai-tools/
https://developers.google.com/workspace/guides/configure-mcp-security
https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-device-code
https://help.openai.com/en/articles/9039756-managing-billing-for-chatgpt-and-the-api-platform
https://platform.claude.com/docs/en/get-api-key
https://ai.google.dev/gemini-api/docs
https://api-docs.deepseek.com/guides/harness
https://openrouter.ai/developers
https://opencode.ai/docs/zen
https://opencode.ai/docs/console/go/
https://opencode.ai/docs/console/api/inference/
https://docs.ollama.com/
https://developers.google.com/workspace/gmail/api/reference/mcp/tools_list/create_draft
https://developers.google.com/workspace/gmail/api/guides/quotas
https://developers.google.com/workspace/guides/quota-pricing
https://developers.google.com/workspace/guides/quota-project-billing-usage
https://learn.microsoft.com/en-us/graph/api/message-createreply?view=graph-rest-1.0
https://learn.microsoft.com/en-us/graph/api/message-createforward?view=graph-rest-1.0
https://blog.modelcontextprotocol.io/posts/2026-07-28/
https://py.sdk.modelcontextprotocol.io/protocol-versions/
https://platform.claude.com/docs/en/api/overview
https://openrouter.ai/developers
https://opencode.ai/docs/go/
A.4 External dependencies and unresolved release decisions
Dependency / decision
Required evidence or resolution
Google MCP registration /
consent
Agent classification, permitted scopes, verification, assessment
if applicable, preview/GA and account support; confirm terms
and data retention/disclosure restrictions.
Architecture & feature contract
75

![](dream_build_assets/image-lyrabflqnmpsoxakqkij.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Dependency / decision
Required evidence or resolution
Gmail draft edits / attach-
ments
Official tool reference has gaps; provider-approved supported
route required, otherwise manual draft flow and explicit unsup-
ported capability.
Google Calendar
Verify tool schemas, elicitation, availability, notification and
mutation semantics on intended accounts.
Google quotas and billing
Project quota and April 2027 enforcement cost plan; no guaran-
tee of free unlimited usage.
Microsoft Graph / Entra
Delegated registration, personal/work consent, headless flows,
tenant restrictions and actual permissions.
Official bot relay
Host capacity/cost, abuse handling, key rotation and privacy
review, independent approval assurance.
Isolation
Platform backend choice, supported OS versions, adversarial
test evidence; unavailable capability disabled.
Desktop
Tauri/webview versus alternatives benchmark and signing/ac-
cessibility verification.
Provider APIs
Verify official endpoints/auth/capability and subscription enti-
tlement; no consumer plan API assumption.
Performance
Reproducible measurements across target environments, adjust
targets on evidence; no benchmark results claimed.
A.5 Decision status and unresolved prototype register
Status
Decision / evidence required
Final
Unified product; Python modular monolith; SQLite default; draft-
only email; shared logical-agent scheduler; durable effects and
independent local approval.
Candidate
Platform isolation primitives; independent device/passkey ap-
proval; Tauri versus native presentation; performance thresholds
and resource constants. Prototype and adversarial evidence re-
quired.
Retained architecture
Optional TypeScript/Prisma/PostgreSQL. Compare Python ser-
vice and direct adapter, retain absent demonstrated benefit.
External
Google OAuth/agent classification and official tool grants, pri-
vacy, quota enrollment; Microsoft delegated consent; bot registra-
tion/hosting; model entitlements; signing requirements.
Unverified targets
All performance and supported-platform claims require real repro-
ducible evidence. No target is a result.
Residual risks
Unconfined third-party code, in-flight external acceptance, com-
promised relay metadata, OS-level contention and data copies
outside controlled storage. No perfect prevention guarantee.
A.6 Design assumptions requiring confirmation
• Subsystem labels Connect and Remote, the exact SDK/CLI names, logical endpoint paths and field
names are design conventions, not previously frozen public API names.
• Native-first OAuth and optional FastAPI broker are selected design directions; provider-supported
registration, callbacks, headless flows, data transfer and compliance requirements govern the actual
deployment.
Architecture & feature contract
76

![](dream_build_assets/image-czplznroefnxsgechhpiv.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
• The official relay is optional for the core; self-hosted bot mode is supported by the common adapter
contract. Relay privacy, hosting capacity, operational budget and assessment obligations require
owner decisions.
• No additional first-party connector beyond the four named account functions, and no new provider
or mandatory infrastructure, is assumed. Existing generic MCP/tool extensibility is retained.
• Desktop shell toolkit, exact isolation mechanism per OS, configurable numerical limits and adaptive
scoring weights remain operator/implementation decisions rather than unsupported universal
guarantees.
CHAPTER B
Glossary and cross-cutting contract index
Term
Meaning
Agent
Versioned role/instructions plus selected model, skills, tools, policy
and finite budget.
Harness
Execution system that owns model context, authorization, tools,
state and outcome evidence.
Provider
External or local inference API; not a tool authorization authority.
Principal
Authenticated owner/tenant/device identity supplied by trusted
host context.
Scope
Exact permitted operation/resource/account; intersected at run-
time.
OAuth
Delegated authorization protocol; user consents to provider app
permissions, not password sharing.
PKCE
Proof Key for Code Exchange; binds code exchange to authoriza-
tion initiation.
MCP
Model Context Protocol; configured external tool/resource adapter
interface.
Dispatch claim
Short-lived engine-owned single-use authorization bound to exact
invocation.
CAS
Compare-and-swap; version-conditioned mutation preventing stale
writes.
Checkpoint
Committed safe boundary with immutable definition, state version
and event cursor.
Idempotency
Repeated identical request may have one effect only where service
supports semantics.
Outcome unknown
External attempt may have succeeded; reconcile before repeat.
Fencing
Monotonic lease version prevents stale worker committing authorita-
tive state.
Provenance
Origin, identity, version and trust classification of data/evidence.
Relay
Optional hosted bot-to-host routing service; does not own agent
authority.
Skill
Reviewed versioned package of instructions/resources; no intrinsic
privileges.
Artifact
Owner-scoped file/output referenced by ID, digest, size and reten-
tion.
Architecture & feature contract
77

![](dream_build_assets/image-demxgncpzxdgznnzyhirl.png)

YANTRA / v1.0.0
MASTER SPECIFICATION
Term
Meaning
Adaptive strategy
Versioned, evidence-guided configuration; not autonomous model
weight training.
B.1 Contract summary
YANTRA v1.0.0 is one runtime with multiple interfaces. The model proposes; the runtime authorizes,
executes, records evidence and respects finite budgets. Connect and Remote preserve local authority.
Optional infrastructure remains optional.
Architecture & feature contract
78

![](dream_build_assets/image-vanqatvwtwhqyfhpqtjw.png)
