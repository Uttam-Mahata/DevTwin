# DevTwin

DevTwin is a personal AI engineering agent. It listens on
Google Chat (as your own user, via `gws`) and Azure DevOps. It answers routine questions from memory,
fixes bugs in isolated git worktrees with the Claude Agent SDK, and opens **draft** PRs. Every outward
action waits for your `/approve` until you turn on more autonomy.

```
 channels (gchat · azdo · local · <plugin>)          Kubernetes pod (single writer)
   │ NDJSON / webhooks                ┌──────────────────────────────────────────────────────┐
   └──► Supervisor ── dedup ── self-loop/command filter ── per-thread mutex                  │
          │                                                                                  │
          ▼  LangGraph StateGraph (checkpointed in Postgres after every node)                │
   sanitize → RAG (pgvector) → STM compaction → triage ─┬─ quick_reply → draft ──┐            │
                                                        └─ deep_engineering ─────┤            │
                              Claude Agent SDK worker (Node) in git worktree ◄───┘            │
                                         │ proposes actions, never executes writes            │
                       governance (deterministic) ─ bypass ─────────────► egress + episodic   │
                                 └─ request_approval → interrupt() ◄─ /approve · /reject      │
                                                                         (self-DM)            │
                                                     └──────────────────────────────────────────┘
```

## Upgrading an existing installation

Reinstall the package and use the `devtwin` CLI. Rename your profile file to
`config/devtwins.yaml`, use the `devtwins` key and update environment variables
to the `DEVTWIN_` prefix. See [the sample configuration](config/devtwins.example.yaml).
Update plugin entry points, webhook URLs and any clients using `devtwin_id`.

The rename changes Kubernetes resource names, database identifiers, memory namespaces
and the `devtwin-handled` tag. Back up existing data and migrate state and tags before
starting polling to avoid processing old events again. There is no automatic migration.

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

## Deviations from the design doc (deliberate)

* **Bare clone instead of `--mirror`.** A mirror's `fetch --prune` deletes the local `devtwin/*`
  branches behind live worktrees, and mirror remotes reject refspec pushes. This layout uses
  `clone --bare` with an `origin/*` refspec, so `origin/main` exists as the doc's provision command
  expects.
* **Separate approval nodes.** The approval notification is its own node (`request_approval`) before
  `hitl_gate`. LangGraph replays an interrupted node on resume, so this keeps the owner from being
  DM'd twice.
* **Readiness via `/readyz`.** The probe checks every devtwin's providers, not one hard-coded
  `gws auth status && az account show`, so it scales to multiple devtwins.
* **StatefulSet update strategy.** StatefulSets have no `Recreate` strategy. With one replica,
  `RollingUpdate` still guarantees at most one pod.
* **Bundle approval.** A reply and its actions are approved as one bundle. A phase-2 draft PR goes
  out on its own only when the reply announcing it may too.
* **DevTwin-prefixed names.** Thread ids are prefixed with the devtwin id (`<devtwin>.gchat_<sha24>`), and the
  memory namespaces gain a devtwin/team level (`("devtwin", id, "semantic", scope)`). This is what makes
  multi-user hosting safe.

See [docs/extending.md](docs/extending.md) for adding providers, devtwins and teams.
