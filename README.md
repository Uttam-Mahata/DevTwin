# DevTwin

DevTwin is a personal AI engineering agent that connects to your communication channels and code
repositories. It answers questions, investigates issues, writes code, and opens draft pull
requests with configurable human oversight.

By default, DevTwin waits for your `/approve` before sending a reply or opening a draft pull request.

## Supported integrations

| Workflow | Existing providers | New providers (preview) |
| --- | --- | --- |
| Chat messages and approvals | Google Chat via `gws` | Slack, Microsoft Teams chats |
| Issues and work items | Azure Boards | Jira Cloud, GitHub Issues, GitLab Issues |
| Pull and merge requests | Azure Repos | GitHub, GitLab.com, Bitbucket Cloud |

See the [integration setup guide](docs/integrations.md) for credentials, event
subscriptions, and limitations. Preview providers have been tested with simulated
API responses. A local provider is available for offline testing.

## How it works

![DevTwin routes incoming events to a quick reply or an engineering task, checks approval rules, then delivers approved actions and saves the outcome.](docs/diagrams/devtwin.png)

[Edit the diagram in Excalidraw](docs/diagrams/devtwin.excalidraw)

### DevTwin running on k3s

In this single-node test on Amazon EC2, the DevTwin orchestrator and PostgreSQL pods
were both ready with zero restarts when the screenshot was taken.

![Terminal output from kubectl get pods -A showing both DevTwin pods 1/1 Ready and Running](docs/screenshots/devtwin-k3s-ec2.png)

### Task 78 — From work item to draft PR

#### Starting from a work item

Task 78 asks DevTwin to add a solved-status filter to the challenge list and preserve
the selected filters in the URL. It also requests a frontend build and a PR against `main`.

![Task 78 describing the status filter, URL behavior, styling, and build requirements](docs/screenshots/devtwin-task-78.png)

#### Reviewing a proposed change

Before opening a draft PR, DevTwin sends the owner the proposed reply, a diff
summary, and the estimated cost. In this example, the worker reports that it couldn't
run the build, tests, or lint checks because the sandbox lacked `socat`. The owner
can reply with `/approve` or `/reject` followed by the thread ID.

![Chat approval request showing a proposed PR, skipped checks, estimated cost, and approval commands](docs/screenshots/devtwin-approval.png)

#### After approval

After the owner approved Task 78, DevTwin opened draft PR 65 and posted the reply.
The confirmation links to the PR and notes that the build, tests, and lint checks
still need to run before merging.

![Chat confirmation for Task 78 showing the approval command, draft PR 65, and outstanding checks](docs/screenshots/devtwin-task-78-approved.png)

### Tasks 79 and 80 — Parallel execution

#### Two sandbox pods run at the same time

The orchestrator started a separate sandbox pod for each task. Both pods were running
when the first worker logged its tool calls.

![Two sandbox pods running alongside the orchestrator and PostgreSQL on k3s](docs/screenshots/devtwin-parallel-pods.png)

#### Task 79 waits for approval

The following audit event shows why Task 79 paused. In supervised mode, the owner
must approve the proposed actions before DevTwin can publish them.

```json
{
  "ts": "2026-12-13T16:32:02.710006+00:00",
  "kind": "audit",
  "event": "graph.gate",
  "gate": "interrupt",
  "reason": "phase 1: supervised mode",
  "risk": "medium",
  "devtwin_id": "uttam",
  "thread_id": "uttam.azdo_wi_79",
  "claude_session_id": "[REDACTED]"
}
```

#### Task 80 reports its verification results

The second worker proposed changes to keyboard and focus handling in a confirmation
dialog. Dependency installation and type checking passed. The build failed on an
empty `/work/package.json`, even with the changes stashed. Unit tests and browser
checks were still outstanding.

![Task 80 approval request with the proposed changes, build error, and successful TypeScript check](docs/screenshots/devtwin-task-80-review.png)

#### Task 80 receives approval and opens draft PR 66

The chat confirmation links to draft PR 66. The posted reply still says the PR
hasn't been opened, but the audit log below confirms its creation after approval.
The build failure remains unresolved.

![Task 80 chat confirmation linking to draft PR 66 and reporting the failed build](docs/screenshots/devtwin-task-80-approved.png)

#### Draft PR 66 in the repository

The repository shows draft PR 66 targeting `main` with no merge conflicts at the
time of the check. The PR description records the failed build and outstanding tests.

![Draft PR 66 for keyboard and focus handling, showing the merge status and verification results](docs/screenshots/devtwin-pr-66.png)

#### Code changes in draft PR 66

Commit `12deeca9` updates the confirmation dialog’s HTML and TypeScript. The diff
shows how the dialog remembers the previously focused element and moves focus to
the Cancel button when it opens.

![Task 80 commit diff showing focus handling in the confirmation dialog](docs/screenshots/devtwin-task-80-diff.png)

#### Audit log for both tasks

The audit log shows both workers finishing and the orchestrator deleting their
sandbox pods and temporary secrets. The owner approved Task 80, and DevTwin
opened draft PR 66 and posted the reply. Task 79 has no approval recorded in this excerpt.

![Audit log for Tasks 79 and 80 showing sandbox cleanup, approval requests, and draft PR 66 for Task 80](docs/screenshots/devtwin-audit-79-80.png)

#### How DevTwin checks for conflicts

Workers edit separate checkouts in parallel. The single orchestrator publishes one draft
at a time per repository URL and target branch. Before pushing, it uses Git 2.38 or newer
to simulate merging the proposed commit with the latest target. The built-in cloud code hosts also check
each active, same-repository `devtwin/` PR targeting that branch.

A conflict stops publication and related work-item updates. The owner receives a private
notice and can request a revision in the same thread. DevTwin retains the checkout and
does not automatically rebase approved changes. These pairwise checks cannot detect
behavioral incompatibilities or later changes. Run CI and check mergeability again at merge time.

## Layout

| Path | What |
|---|---|
| `src/devtwin/domain.py` | Provider-neutral types (`InboundEvent`, `OutboundMessage`, `ProposedAction`, thread keys) |
| `src/devtwin/registry.py` | Plugin registry (entry points `devtwin.channels`, `devtwin.codehosts`, `devtwin.llms`, `devtwin.embedders`, `devtwin.sanitizers`) |
| `src/devtwin/providers/` | `gchat` (gws CLI), `azdo` (service hooks + az CLI + MCP), `local` (dev/e2e) |
| `src/devtwin/graph/` | `DevTwinState`, nodes, deterministic `governance.decide()`, prompts, builder |
| `src/devtwin/memory/longterm.py` | Semantic/episodic tiers, per devtwin plus a shared team tier |
| `src/devtwin/execution/` | Worktree manager, worker subprocess bridge |
| `src/devtwin/runtime/` | Supervisor, self-DM commands, dedup/egress ledgers, dependency container |
| `worker/` | Node 22 Claude Agent SDK worker and its PreToolUse policy |
| `deploy/` | Dockerfile, Kubernetes base and a single-node k3s e2e overlay |
| `infra/ec2/` | Ephemeral single-instance e2e harness (`up.sh` → `e2e.sh` → `down.sh`) |

## Quick start (local, no cloud)

```bash
uv sync && (cd worker && npm ci)
uv run pytest                 # 18 graph/provider/governance tests, offline
(cd worker && npm test)       # PreToolUse policy tests
cp config/devtwins.example.yaml config/devtwins.yaml   # edit, then:
DEVTWIN_DATABASE_URL=postgresql://... DEVTWIN_CLAUDE_TOKEN_FILE=~/.config/devtwin/claude_oauth_token \
  uv run devtwin serve
```

With no `DEVTWIN_DATABASE_URL`, everything runs in memory (handy for dev). Use `llm.provider: heuristic`
for a fully offline run.

## Self-DM commands

* `/approve <thread_id> [edited reply]`: release a paused draft, optionally replacing the text
* `/reject <thread_id> [reason]`: drop it (the worktree is cleaned up)
* `/remember [--team] [scope:<repo>] <fact>`: write semantic memory (personal or team)

Messages that arrive in a thread while it waits for approval are backlogged. They run after your
decision, so a paused draft is never silently lost.

## Rollout phases (`governance.rollout_phase`)

1. Everything goes through `/approve`.
2. Adds autonomous low-risk replies in 1:1 DMs with `known_teammates`, plus draft PRs announced in
   such DMs.
3. Adds high-confidence (≥ `autonomy_min_score`) quick replies in `autonomous_spaces`, with a footer.

These are always gated: high risk, work-item mutations, sanitizer-flagged input, and public replies
outside the phase-3 whitelist.

## Security model

* The worker runs with `permissionMode: "dontAsk"` and a fixed tool allow-list. A deterministic
  `PreToolUse` hook (`worker/src/policy.mjs`) blocks `git push`, force operations, `az`/`gh`/`gws`
  writes, MCP write tools, env/`/proc` inspection, credential paths and cloud metadata endpoints.
  The worker **proposes** PRs and work-item changes. Only egress executes them, after governance.
* `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1` strips Claude credentials from tool subprocesses. Git push
  auth goes through `GIT_CONFIG_*` env, never argv or `.git/config`.
* Untrusted text is sanitized (control chars, delimiter spoofing, injection phrasing, optional Model
  Armor) and wrapped in `<external_input>`.
* Egress is idempotent (ledger keyed by thread + event + action). Inbound events are de-duplicated in
  Postgres.

## gVisor sandbox backend (`DEVTWIN_WORKER_BACKEND=gvisor_pod`)

Opt in with the `deploy/k8s/components/gvisor-sandbox` kustomize component. Each engineering run is a
short-lived Pod with `runtimeClassName: gvisor`:

* It runs under gVisor's user-space kernel (`runsc`) and as non-root, with no service-account token and
  no capabilities.
* It mounts only this task's self-contained checkout, plus a per-devtwin `~/.claude` for session resume.
* A NetworkPolicy blocks cluster, private and metadata ranges. A fail-closed gate in the worker refuses
  to start until Postgres, the orchestrator and metadata are confirmed unreachable, because policy rules
  land a few seconds after pod start.
* The only credential inside is the Claude token, in a one-shot Secret. Code-host credentials never
  enter: credentialed MCP servers are dropped, and pushes and PRs stay in the orchestrator behind HITL.

`infra/ec2/remote.sh` installs a pinned gVisor release on k3s and smoke-tests it.

## Live test (real Google Chat + Azure DevOps)

```bash
cp infra/ec2/live.env.example infra/ec2/.state/live.env   # fill in; git-ignored
# secrets in ~/.config/devtwin/: claude_oauth_token, azdo_pat, gws_credentials.json (gws auth export --unmasked)
INSTANCE_TYPE=t3.xlarge ./infra/ec2/up.sh && MODE=live ./infra/ec2/e2e.sh   # ...test... then ./infra/ec2/down.sh
```

The devtwin polls the command space and Azure DevOps (work items newly assigned to you), so no public
webhook endpoint is needed. Approval requests and "✅ Done" summaries post to the command space.
Finished work items are tagged `devtwin-handled`.

See [docs/extending.md](docs/extending.md) for adding providers, devtwins and teams.
