# Module: adapters

## Purpose

Own external protocol adaptation for the public CLI, local Control Plane, and coding-agent runtimes. Adapters decode external inputs, invoke inward public contracts, and project safe output. They do not own Application validation, execution semantics, persistence formats, capability policy, or platform automation.

## Dependencies

Adapters may import public APIs from `application`, `execution`, `models`, `config`, `providers`, `ai_services`, `agent`, `agent_engine`, `tools`, `case_dsl`, `core`, and `report`. Inward modules must not import `adapters`. Adapter subpackages must not form cycles. SDK inference objects remain private to `agent_engine` rather than adapter APIs.

## Public Interface

- `adapters.cli` owns the `fsq` Click command tree and exports `main`.
- `adapters.control_plane` owns `ControlPlaneServer`, `ControlPlaneServerOptions`, `run_control_plane`, and the documented HTTP/SSE/static API.
- `adapters.coding_agent` implements public Agent runtime protocols by assembling FSQ requests/tool bindings and consuming neutral `agent_engine` results/events. Composition roots consume its public runtime factory and the documented `DefaultCodingAgentRuntime` concrete implementation export.

The installed scripts target canonical `fsq_agent.adapters.cli:main`. Existing `fsq_agent.cli` and `fsq_agent.control_plane` packages remain compatibility entries for documented public symbols only, and each compatibility symbol references the canonical adapter object. Old private transport submodule imports are unsupported and absent.

Detailed CLI and Control Plane transport contracts remain specified in `fsq_agent/cli/SPEC.md` and `fsq_agent/control_plane/SPEC.md`. CLI `fsq quick-test run` supports optional `--app`, `--save [module/slug|path]`, and `--spec <-|file>` alongside optional project-root `fsq.yaml` precedence (`CLI flags / --spec > fsq.yaml > built-in defaults / goal inference`), and `fsq quick-test replay <case.fsq.yaml>` provides zero-Workspace strict replay with `--app`, `--device`, `--url`, `--sandbox`, and `--spec <-|file>` (`CLI flags / --spec > fsq.yaml > Case header appId / built-in defaults`). Non-passing or error machine envelopes inline a sanitized `QuickTestDiagnosis` payload. Control Plane Quick Test transport exposes `/api/control-plane/quick-test/runs` (with optional `app` and Windows `sandbox`), `/name-suggestion`, `/save-case`, `GET /cases`, and `POST /replay` for zero-Workspace single-Case record, save, browse, and strict replay over the shared task/SSE pipeline. Both surfaces configure and use the single active OpenAI, Azure OpenAI, DeepSeek, Google Gemini, Kimi, or GitHub Copilot Provider through Application/Providers and explicitly project supplier identity. Kimi region is decoded and presented by adapters, while fixed endpoint mapping, model eligibility, pagination, credentials, and inference remain inward-owned.

## Internal Structure

- `cli/`: CLI parsing, presentation, output modes, exit mapping, and optional `--sandbox <backend>` process delegation (`_windows_sandbox.py` for `wsb`).
- `control_plane/`: Control Plane HTTP/SSE/static transport, projections, and state.
- `control_plane/static/`: Generated Control Plane package data.
- `coding_agent/`: FSQ-to-agent_engine request/tool/output assembly, context policy, business event/result adaptation, and public runtime factory.
- Adapter-private `_*.py` files are not imported by inward modules.

## Python Architecture

- Architecture level: Level 3 Layered Application.
- Public API: transport entry points plus the Coding Agent runtime factory consumed by composition roots.
- Domain boundaries: external protocol decoding and presentation only.
- Boundary models: Click values and HTTP/JSON/SSE dictionaries remain at adapter boundaries.
- Dependency direction: adapters depend inward; Application and lower modules never import adapters.
- Rationale: the entry surfaces coordinate frameworks, state, static delivery, and inward services without requiring another domain layer.

## Error Handling

Adapters map stable inward failures into documented exit codes or safe HTTP/SSE responses. Compatibility paths preserve exception identity, state identity, redaction, and output behavior.

## Current Invariants

- Public compatibility packages do not duplicate transport implementations, package data, or mutable state.
- CLI and Control Plane business operations continue through Application.
- Control Plane HTML, JavaScript, CSS, `entry-assets.json`, and all referenced generated assets are runtime package data included in both wheel and source distribution. Installed `fsq ui` resolves these resources from the installed package without a frontend source tree, Node.js, or runtime asset download.
- CLI and Control Plane use the same public Execution services; adapter-private modules do not implement lifecycle or recording policy.
- CLI and Control Plane composition roots inject the same Coding Agent runtime implementation into SDK-neutral Agent orchestration. Application and inward packages never import `adapters.coding_agent`.
- Assertion evaluator construction consumes `ai_services`; configured supplier access consumes `providers`. Neither transport nor runtime adapters invoke OpenAI, Agents, or Google GenAI SDK inference directly.
- CLI keeps this composition in a private helper rather than in command handlers. The helper may construct `FsqAgent` with the public Coding Agent runtime factory and return the SDK-neutral collaborator expected by Application, but it does not validate requests or own execution policy.
- Optional CLI `--sandbox wsb` delegation for Windows `case create`, `case test`, `quick-test run` (including `--app` and host-side `--save` promotion), and `quick-test replay` lives in an adapter-private CLI helper (`adapters/cli/_windows_sandbox.py`). It wraps a disposable `wsb.exe` guest CLI invocation, renders `sandbox.mounts` into `.wsb` `<MappedFolders>` (automatically mounting a local `.exe`'s parent directory read-only to `C:\fsq_app` and rebasing the guest launch path to `C:\fsq_app\<exe_name>` when `mounts` is omitted), runs `sandbox.setup` sequentially inside the guest under `setup_timeout_seconds` with clean termination and `diagnosis.stage="sandbox_setup"` attribution on failure or timeout, keeps the host Sandbox client window non-activating at the bottom of the Z-order, relays inner CLI protocol records with guest-to-host path rebasing, recovers passing guest `recorded.fsq.yaml` through the shared staging directory for host-side `--save` promotion (stripping guest sandbox paths before atomic write to `fsq-tests/...`), restores host Workspace metadata, and stops the Sandbox on teardown without altering inward Application, Execution, or Driver contracts.
- Module relocation does not change CLI, HTTP, SSE, frontend, workspace, Case, evidence, report, Provider, or Runs contracts.
