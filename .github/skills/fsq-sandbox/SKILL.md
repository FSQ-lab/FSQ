---
name: fsq-sandbox
description: "Initialize or recreate a Windows Sandbox for FSQ only when the user explicitly invokes /fsq-sandbox. Prepare a pinned checkout wheel, offline dependencies, a sandbox configuration, guest initialization, and persistent results; report administrator, reboot, credential, or GUI blockers explicitly."
argument-hint: "[optional Windows test goal; optional approved installation materials]"
user-invocable: true
disable-model-invocation: true
---

# FSQ Sandbox

Prepare a repeatable, disposable Windows desktop containing Python and the current
FSQ checkout. Run FSQ **inside** that desktop, never against the host desktop.
This is an operator workflow, not an additional supported FSQ runtime/backend.

## Authorization and safety

- Run only on an explicit `/fsq-sandbox` invocation. Creating this skill is not
  permission to install host features, reboot, launch a sandbox, or run a test.
- Explain the proposed operations before executing them. Ask before launching
  the prepared sandbox if the invocation only requests preparation.
- Ask whether the operator prefers manual administrator steps or an explicit
  UAC handoff. Use UAC only after the operator approves it; approval to invoke
  this skill alone is not approval to elevate. Reboot is always a separate
  manual step. Never change execution policy, disable TLS validation, disable
  organization policies, or force-close an existing Sandbox.
- Do not alter project source, dependency manifests, SPECs, or ignore rules.
  Necessary project changes still require `/spec-driven`.
- Keep generated files outside the repository, by default under
  `%LOCALAPPDATA%\FSQ\Sandbox`. Do not overwrite or recursively delete an
  existing environment. Every preparation creates an independent directory.
- Never copy user profiles, `.fsq` credentials, browser profiles, `.env`, or the
  whole repository into a share. Never ask for secrets in chat or task files.
  Do not bake credentials into a wheel or installer.

## 1. Inspect prerequisites

Read-only checks:

```powershell
Get-CimInstance Win32_OperatingSystem | Select-Object Caption, Version, OSArchitecture
Get-Command WindowsSandbox.exe, wsb.exe -ErrorAction SilentlyContinue
Get-WindowsOptionalFeature -Online -FeatureName Containers-DisposableClientVM
```

The feature query can require elevation. Report an unavailable query as
**unverified**, not as "feature disabled." Check supported Windows edition,
firmware virtualization, memory/disk capacity, and nesting when the host is
itself a VM. For a managed Dev Box, obtain administrator confirmation of nested
virtualization; installed Hyper-V tools alone prove nothing.

## Durable progress and administrator handoff

Before provisioning, save a new request record under
`%LOCALAPPDATA%\FSQ\Sandbox\requests\<unique-id>\request.json`. Record the schema,
exact goal (or no goal), source HEAD/dirty state, permission choice, material
directory, and current stage. Never store credentials. Retain the exact path in
the handoff. On "continue", find and read that request; if several requests are
pending, ask which to resume. Never silently create another GUI task.

A non-elevated feature query is **not** a terminal failure. When feature setup
is needed:

- With manual setup selected, provide the administrator command below.
- With explicit UAC approval, use
  [the feature helper](./scripts/Enable-FsqSandbox.ps1) via an elevated
  Windows PowerShell process. It only inspects/enables Sandbox, uses
  `-NoRestart`, and writes a new structured result. Never use an execution
  policy bypass or register an automatic reboot/login task.

```powershell
$helper = (Resolve-Path '.\.github\skills\fsq-sandbox\scripts\Enable-FsqSandbox.ps1').Path
$result = Join-Path $env:LOCALAPPDATA ('FSQ\Sandbox\prerequisites\feature-' + [Guid]::NewGuid().ToString('N') + '.json')
$process = Start-Process -FilePath "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" `
  -Verb RunAs -ArgumentList ('-NoProfile -File "{0}" -ResultPath "{1}"' -f $helper, $result) -PassThru -Wait
```

Inspect both the process exit code and the JSON. A denied UAC prompt, blocked
script, missing result, wrong administrator identity, or `failed` state is an
explicit blocker, not success. `enabled` only confirms feature state; still
check the launcher and nesting. `restart_required` means installation cannot
be used yet.

Manual alternative, in an **administrator PowerShell**:

```powershell
Enable-WindowsOptionalFeature -Online -FeatureName Containers-DisposableClientVM -All
```

Save the feature result and mark the request `awaiting_restart` or
`awaiting_admin`. **Continue independent work**: freeze the checkout, build the
wheel, cache verified installation materials, and run preparation-script checks.
Do not launch Sandbox while a feature change is pending. Only then hand off the
remaining manual action with exact resume paths and completed/blocked stages.
After the operator returns, recheck prerequisites and reuse verified materials;
do not repeat successful installation, rebuild an unchanged snapshot, discard
results, resubmit a goal, or ask the operator to start over.

Use the official [installation requirements](https://learn.microsoft.com/en-us/windows/security/application-security/application-isolation/windows-sandbox/windows-sandbox-install).
Windows 11 24H2+ Sandbox may lack inbox Store applications including Calculator
and Notepad. Neither host installation nor `calc.exe` existence proves guest
application availability. Check the actual guest before selecting a smoke test.

## 2. Resolve and freeze installation materials

Default to the **current checkout snapshot**, including approved working-tree
changes. Report its HEAD and dirty state; do not silently substitute PyPI FSQ or
an older installed wheel. Prepare a disposable build copy containing only
package/build inputs. Exclude credentials, caches, Runs, local configuration,
and unrelated untracked files. Preserve the checkout unchanged.

Use the package's existing build tooling and pinned build requirements. If the
Control Plane will be used, build the matching frontend in the disposable copy
using `npm ci` and `npm run build` **before** building the wheel. A CLI-only wheel
must be labeled CLI-only; never promise `fsq ui` works without frontend assets.
Use `uv build --wheel --out-dir <wheel-directory>` or the existing equivalent;
do not install build tools until the chosen command reports they are missing.
Record the build inputs and commands. Stop on dependency, TLS, or build errors.

Prepare:

1. An approved, fixed Python **3.11+ x64 full offline installer** from
   `https://www.python.org/downloads/windows/` (not the embeddable distribution
   or a web installer). Record the version and verify its publisher signature
   and operator-approved SHA-256. Do not infer trust from a locally computed
   digest alone.
2. One FSQ wheel built from that snapshot.
3. All transitive Windows x64 wheels for the selected Python ABI in the same
   wheel directory, including dependencies used only by the Windows Driver.
   Resolve using a Windows interpreter matching the guest. For example:

   ```powershell
   & $MatchingPython -m pip download --only-binary=:all: --dest $Wheels $FsqWheel
   ```

   Use an explicitly approved package index. If a binary is unavailable, stop
   and resolve the material requirement; do not compile inside Sandbox or fall
   back to live, unpinned installation. Preserve the resolved wheelhouse and
   generated hash manifest so recreations use the exact same bytes.
4. The intended application. First detect what actually exists in Sandbox.
   For additional software, obtain the approved installer, checksum, silent
   arguments, license/permission, and expected installed path. The bundled
   initializer deliberately does not execute arbitrary application installers:
   perform approved application preparation separately inside the guest, or
   stop with that prerequisite. Never download a guessed installer.

An existing approved cached bundle can be reused after hash verification.
Changing Python, FSQ, dependencies, or application materials creates a new
bundle; do not call it the same environment.

## 3. Prepare the launch directory

Use [the host script](./scripts/New-FsqSandbox.ps1):

```powershell
$prepared = & '.\.github\skills\fsq-sandbox\scripts\New-FsqSandbox.ps1' `
  -PythonInstaller $Installer `
  -PythonInstallerSha256 $ApprovedInstallerSha256 `
  -WheelDirectory $Wheels
```

Optionally supply `-Goal $Goal` to include one user-authorized test goal.
Preparation does not launch anything. The script creates:

- `input`: copied installer/wheels, guest script, and a hash manifest; mapped
  read-only into the guest as `C:\FSQInput`.
- `output`: a fresh writable share at `C:\FSQOutput`; contains initialization
  status/logs and exported Runs. Anything inside the guest can write here;
  never place trusted host scripts or important data in it.
- `sandbox.wsb`: 8 GB RAM by default; networking enabled for Provider/test
  requests; clipboard, microphone, and camera sharing disabled.

`input` is frozen after preparation. Both source and staged wheel sets must
contain exactly one FSQ wheel. Start a newly prepared bundle after any edit;
never edit a live input share to change a task in flight.

## 4. Launch and observe

When authorized, use `-Launch` during preparation, or explicitly open the
returned `Configuration` path after confirming Sandbox is available. If an
existing Sandbox is running, stop and ask instead of closing it. In this case
the host script refuses `-Launch`.

The `.wsb` `LogonCommand` runs
[the guest initializer](./scripts/Initialize-FsqSandbox.ps1) in the Sandbox
logged-on desktop. It verifies all staged hashes, installs Python and an
isolated venv from the offline wheelhouse, runs `pip check`, checks FSQ and the
Windows backend imports, and writes status into the output share.

Poll only the returned directory's `output\status.json`. Use a bounded wait
(initially 10 minutes), showing the actual stage and log paths. A missing,
stale, malformed, or timed-out status is not success. Do not start another
Sandbox or resubmit a goal to recover from an unknown outcome.

Statuses:

| State | Meaning |
|---|---|
| `initializing` | Guest preparation is still running; inspect `stage`. |
| `environment_ready` | Python/FSQ imports and package checks passed; no GUI task ran. |
| `awaiting_provider` | Environment is ready, but a goal needs user-level Provider setup. |
| `running` | The single requested FSQ goal is executing. |
| `completed` | FSQ process ended; inspect its exit code and persisted result, not just this state. |
| `failed` | Initialization failed; inspect `stage`, safe error, and guest logs. |

No goal means initialization only. Do not invent a smoke test or operate an
application without a user-authorized goal. A ready environment does not prove
application availability, unlocked-desktop input, rendering, or model connectivity.

## 5. Provider setup and optional execution

Do not copy host Provider secrets automatically. If blocked on Provider setup,
ask the operator to configure it **inside Sandbox**, using the hidden-input CLI
or a working guest-local Control Plane. The guest Python is:

```powershell
C:\FSQ\venv\Scripts\python.exe
```

For example, the operator can privately run:

```powershell
& 'C:\FSQ\venv\Scripts\python.exe' -m fsq_agent.cli providers configure github_copilot
```

After configuration, the operator can continue the original goal once:

```powershell
& 'C:\FSQInput\Initialize-FsqSandbox.ps1' -ResumeGoal
```

`-ResumeGoal` does not reinstall packages and refuses to repeat an already
submitted goal, including failed/cancelled/unknown executions. A new task needs
a new explicitly authorized preparation. Provider status is not a connection
test. FSQ owns actual model calls, application identification, and GUI actions.

The execution command uses the **guest venv**:

```powershell
& 'C:\FSQ\venv\Scripts\python.exe' -m fsq_agent.cli `
  --output jsonl --non-interactive quick-test run --platform windows --goal $Goal
```

Its stdout, stderr, exit code, and Quick Test workspace copy are exported under
`C:\FSQOutput`. Do not label nonzero exits or lost terminal facts as passing.
Do not install an application, click permission prompts, or modify guest
security policy just because a goal failed; report the prerequisite.

## 6. Recreate and report

Closing Sandbox destroys its internal installation and credentials. Copy out
results before closing; never close another task's Sandbox. Reusing the running
instance retains state and is not a fresh environment. Reinvoke the skill with
the verified material bundle for a new independent launch directory.

Report the source snapshot, Python/material hashes, configuration/output paths,
actual initialization state, Provider/application blockers, actual Run outcome,
and what was not verified. For GUI acceptance, require evidence of correct
input, screenshot content, and target state. Disconnected/unattended desktop
support is a separate test, never inferred from successful installation.

See [Sandbox configuration](https://learn.microsoft.com/en-us/windows/security/application-security/application-isolation/windows-sandbox/windows-sandbox-configure-using-wsb-file)
and [CLI session limitations](https://learn.microsoft.com/en-us/windows/security/application-security/application-isolation/windows-sandbox/windows-sandbox-cli).

## Validate this skill without launching Sandbox

Run [the fixture-based checks](./scripts/Test-FsqSandbox.ps1) under Windows
PowerShell 5.1 and PowerShell 7 when available:

```powershell
& '.\.github\skills\fsq-sandbox\scripts\Test-FsqSandbox.ps1'
```

They create and clean only an independent temporary test directory. Fixture
installers and wheels are inert: no package, Windows feature, GUI application,
or Sandbox is installed or launched. These checks do **not** substitute for a
real guest initialization and GUI acceptance test.
