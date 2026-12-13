# DevTwin

DevTwin is a personal AI engineering agent that connects to your communication channels and code
repositories. It answers questions, investigates issues, writes code, and opens draft pull
requests with configurable human oversight.

By default, DevTwin waits for your `/approve` before sending a reply or opening a draft pull request.

## Supported integrations

- **Google Chat** — Read and reply to messages as your own user through `gws`.
- **Azure DevOps** — Track work items and open draft pull requests.

## How it works

![DevTwin routes incoming events to a quick reply or an engineering task, checks approval rules, then delivers approved actions and saves the outcome.](docs/diagrams/devtwin.png)

[Edit the diagram in Excalidraw](docs/diagrams/devtwin.excalidraw)

### Concurrent tickets

Workers edit separate checkouts in parallel. The single orchestrator publishes one draft
at a time per repository URL and target branch. Before pushing, it uses Git 2.38 or newer
to simulate merging the proposed commit with the latest target. Azure DevOps also checks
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
