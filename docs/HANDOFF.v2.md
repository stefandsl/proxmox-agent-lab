# HANDOFF v2 - the improved prompt

This is the handoff prompt after one full pass of the work. Version 1 (`HANDOFF.md`, written with Astra) was good on
scope and on test evidence. It was weak in six places that the build exposed. Version 2 fixes those and aims higher.
Method: Felix Rieseberg's three kinds of ambition (altitude, depth, range), applied where they fit.

## 1. The goal beyond the goal

Stefan gives an agent its own computer in one minute, watches it work, and can prove at any time that the lab is
isolated and recoverable. The installer is how he gets there. It is not the goal.

## 2. Which kinds of ambition fit

- **Altitude: yes.** The installer serves an outcome (agents working on private desktops, safely). There is a higher rung.
- **Depth: yes.** Isolation and recovery are claims. They need a judge that is not the builder.
- **Range: yes, small.** The result must land with a junior operator. Two outside fields help: technical writing for
  operators, and offensive security. Skipped: visual design beyond a clean console.

## 3. The plan

### Altitude ladder

1. **Install and prove.** One pasted command gives a login screen, a working desktop and a second desktop created from
   the frontend. Every claim in the test report has a status and evidence.
2. **Keep it proven.** The lab carries its own acceptance test (`acceptance`). It runs after every install, upgrade and
   reboot. Isolation is rechecked from inside a desktop each time, not assumed.
3. **Replace the ritual.** Today "is the lab safe?" is answered by reading a report. Aim for a lab that answers by
   itself: a scheduled acceptance run, a drift report against the manifest, and an alert when a desktop can reach
   something it should not. Show from the journal that it would have caught a real drift. *Not started. Needs the live node.*

### Depth: what a top professional would do

1. **Not asked for in v1:** audit the upstream runtime for isolation before trusting it. This found three real gaps
   in Screenbox 0.16.1 (shared data volume, unauthenticated screen server on a shared network, Docker API proxy
   reachable from desktops). See `docs/DECISIONS.md`, D2.
2. **Rawest material:** the upstream source at the pinned commit and the live network behaviour from inside a desktop.
   Not the README, which says "fully isolated".
3. **Methods and tools:** a default-deny policy tested by negative cases; network probes run from inside the desktop;
   a simulator that records every command so "no write before the check" is provable; digest pinning end to end.
4. **Outside judge:** the acceptance test, written so that it fails when the protection is removed (two tests prove
   that it can fail). A real-services CI job. A reviewer from another vendor with no access to the builder's reasoning.

**Hard target, treated as reasonable:** an agent with a root shell in desktop A gets zero bytes of desktop B, zero
connections to the control plane, and the lab can show it in under five minutes on any day.

### Range

Verbs, not nouns: *get a junior to run it right the first time; let Stefan trust a claim without reading code;
stop a curious agent from wandering.*

| Field | The job they would do | Method or tool |
|---|---|---|
| Operator technical writing | Make the first run impossible to get wrong | One command, defaults read from the node, the plan before any change, every error with its next step |
| Offensive security | Try to leave desktop A | Probes from inside the desktop; policy bypass attempts; batch requests; credentials in URLs |
| Site reliability | Make the second run boring | Journal with intent records, reconcile on resume, rollback with a preview |
| Release engineering | Make the bytes provable | Deterministic payload, commit-pinned download, digest chain, real negative download tests |

## 4. What it needs

| Need | State |
|---|---|
| Private GitHub repository, push rights | present |
| Proxmox node for the live run | missing, Stefan provides |
| A place to run real Docker before the live run | **missing**: GitHub Actions is blocked on private repositories for this account (billing), WSL does not start on the development PC |
| Read-only repository token for the operator | missing, Stefan creates it |
| Windows template for the full-desktop profile | optional, Stefan provides |

## 5. The rewritten prompt

```text
You are the implementation engineer for Stefan's private agent lab on a dedicated Proxmox VE node.

OUTCOME. Stefan pastes one command in the node shell, answers "use default settings?", and ends at a login screen.
From the dashboard he creates a second desktop, hands its key to an agent, watches the same screen the agent sees,
and takes control when he wants. At any time one command proves that the lab is isolated and recoverable.

Work like the Proxmox community helper scripts for the operator (one paste, defaults read from the node, a plan
before any change, checkmarked steps, the URL at the end) and like a security reviewer for everything else.

DO THIS, IN THIS ORDER.
1. Audit before you reuse. Start from Screenbox at a pinned commit. Before trusting any isolation claim, read how a
   desktop is created, what it mounts, which networks it joins, what listens without authentication, and who can
   reach the Docker API. List every gap with file and line. Close each gap in your integration and name the test
   that proves it. If a gap cannot be closed without changing upstream, make the smallest patch, verify it by
   digest, and record the license duty.
2. Build the installer: a Bash launcher that only checks, downloads, verifies and starts; an engine with a
   manifest, a step journal with intent records, reconcile on resume, and rollback in two steps (preview with an
   id, then apply that id). The engine does the whole guest path itself: verified cloud image, VM with ownership
   tags, cloud-init with an injected host key, authenticated channel, packages with bounded retries, services,
   first desktop. The operator never logs into a guest to finish. Ship a simulator that records every command.
   It is selected only by an explicit flag and never as a fallback.
3. Put one console in front of the runtime: operator login, one agent key per desktop with a default-deny tool
   policy, four lifecycle words with one meaning each (stop keeps disk and loses RAM; start; reset to a clean
   baseline; export what must be kept), and an inventory that says "Proxmox VM" or "desktop container".
4. Private distribution: commit-pinned download through the GitHub Contents API, launcher digest checked by the
   operator command, payload digest checked by the launcher, no redirect followed with a credential, a local
   bundle that uses the same check.
5. Operator guide in Italian for a junior: where each command runs, what appears on success, how to recover.

RULES.
- The inventory is the scope. A wrong node, a production route, an occupied VMID or a full storage stops the run
  before any write. Changes to the node itself (a new isolated bridge, a storage content type) happen only when the
  inventory asks, appear in the plan, and are undone by a full rollback.
- Secrets never enter Git, logs, URLs, command arguments or a desktop.
- Every claim carries a label: observed, derived or inferred. Every test result carries a status: PASS (fixture),
  PASS (real services), PASS (live PVE), FAIL or PENDING with the exact missing dependency.
- Before you accept "pending" for real services, try every runner you can reach: CI, a local container runtime,
  a disposable VM. If none works, tell the owner at once the single action that unblocks it. Do not keep it for
  the final report. Meanwhile do not stop and do not simulate silently: build a faithful fake from the upstream
  source, label its results as fixture, and write the real-services job so it runs unchanged later.
- If private publishing is blocked, commit locally, keep a portable Git bundle, and report the one missing action.

THE JUDGE. You do not grade your own work.
- An acceptance command that runs on the installed lab with no model and no paid key: an agent types a marker into
  a real browser through its scoped endpoint; the operator's view changes; files survive stop and start; agent B
  is refused on desktop A by every tool; from inside desktop A, probes to desktop B, the control plane, the Docker
  API, the VM and the lab network all fail; A sees only its own folder of shared storage; reset gives a clean
  desktop and keeps the export. Prove that this test can fail by removing a protection in a test.
- Real negative tests of the download path: wrong token, wrong digest, HTTP error, corrupt bytes, a hostile launch
  folder. Each stops before any release code runs, shown by a side effect and not only by silence.
- Recovery tests that interrupt the run right after a VM exists and during guest setup, then rerun.
- One review by a different model vendor that sees the repository and not your reasoning. Three rounds at most.

PASS BAR. Fixture suites green. Download tests green against the real private repository. Zero open isolation gap
without a named test. Test report with no unlabelled claim. Then, on the live node: acceptance fail=0 after
install, after a guest reboot and after a second install that creates zero resources.

LATER, WHEN STEFAN OPENS THE LIVE TEST. Inspect read-only, run plan, compare with the scope he gave, install,
run acceptance, fix what fails with a new pinned release. Stop and ask only for: scope beyond the inventory, risk
to existing data, cost, the node's management route, or anything that needs hands on the hardware.
```

## 6. Next

The highest rung that can be finished now is rung 1 up to the pass bar "fixture suites green, download tests green".
Rung 2 exists as a command (`acceptance`) and waits for real Docker. Rung 3 waits for the live node.

## Arena result (blind, judged by a different vendor)

The two prompts were given to GPT-6.2 Astra with neutral labels in random order. Verdict: **v2 wins, confidence medium**,
because it tests isolation from inside the desktop and requires the test to catch a removed protection.
The judge named three things v1 did better (the guest provisioning stages, recovery tests that interrupt provisioning,
the Git bundle fallback) and the biggest gap of v2 (it let real-service testing stay pending without making the agent
look for a Docker-capable runner). All four are now in the prompt above.

## What changed from v1, and why

| v1 | v2 | Reason found during the build |
|---|---|---|
| "Reuse Screenbox functions" | Audit isolation first, list gaps with evidence | The README says "fully isolated". The source says otherwise in three places. |
| Tests listed as a table of evidence | An acceptance command that ships with the lab and can fail | A report goes stale. A command does not. |
| "When CI lacks Docker, record the dependency" | Build a faithful fake, label it, keep the real job ready | Both Docker paths were closed. Work had to continue without lying about status. |
| Operator runs plan, then install, with an inventory | One command, defaults from the node, plan in the middle | Stefan's reference is community-scripts.org. A junior should not hand-write TOML. |
| "Respect existing node networking" | Node changes only on request, in the plan, reversible | A stock node has no isolated bridge. Refusing to help makes the junior edit `/etc/network/interfaces` by hand. |
| "Define whether stop preserves RAM" | Stated: disk kept, RAM lost | One meaning, used in UI, tests and guide. |
| Builder writes the test report | A different vendor reviews, capped at three rounds | The builder is the wrong judge of its own claims. |

## The short prompt, improved

Stefan's own request was one line with several jobs in it. A sharper form:

```text
Read HANDOFF.md. Build the private Proxmox agent lab it describes and publish it to a new private repository.
Before reusing any upstream runtime, audit its isolation from the source and close every gap with a test.
Make the first run feel like a community-scripts.org helper script: one paste, defaults, plan, done.
Use the reverse-engineering tools only where a claim depends on a shipped artifact, and say which claims are
observed, derived or inferred. When the build is done, run one gauntlet: an arena for the handoff prompt (old
against new, blind), a council of three reviewers with different lenses on the repository, and a devil's advocate
on the test report. Three rounds at most. Then improve the software-factory and gauntlet skills with what the
run taught, and give me the repository URL, the exact commands, the test report and the list of what only I can do.
```
