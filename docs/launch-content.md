# Digital Twin launch copy

## Blog post

### An engineering digital twin that knows when to ask before it acts

Engineering teams spend a surprising amount of time answering repeat questions, tracking down
decisions, and turning small bug reports into code changes. A useful engineering assistant should
help with that work without getting a blank check over a team's repositories or conversations.

This project explores that balance with an autonomous engineering digital twin: a service that
connects Google Chat and Azure DevOps, recalls relevant team knowledge, and can investigate bugs in
an isolated Git worktree with the Claude Agent SDK.

The design separates conversation orchestration from code execution. Incoming events pass through a
supervisor that de-duplicates messages, filters self-generated commands, and serializes work per
thread. A checkpointed LangGraph pipeline sanitizes input, retrieves long-term context, compacts
short-term memory, and triages each request. Straightforward questions can take a quick-reply path;
engineering work can be handed to a worker in its own worktree.

The important part is the boundary around action. Deterministic governance evaluates proposed
responses and changes. By default, the twin drafts its response and pauses for a human `/approve` or
`/reject`; external writes are not performed by the worker. The project also includes a restrictive
worker tool policy, input sanitization, idempotent egress, and an optional gVisor-backed Kubernetes
sandbox for engineering runs.

The result is a practical foundation for assistance that can use context and do real engineering
work, while keeping approvals, credentials, and outward-facing actions under explicit control. It is
designed to be extended: providers, language models, embedders, and sanitizers can be registered as
plugins, and each person's twin keeps its own credentials, worktrees, threads, and personal memory.

This is an experiment in making engineering automation useful without making it opaque: let the
system gather context and prepare work, make its decisions inspectable, and keep the human in charge
of what leaves the system.

## LinkedIn post

What does it take to run an AI coding agent in Kubernetes without giving it the keys to the cluster?

This digital twin has an optional gVisor backend that starts a short-lived Kubernetes Pod for each
engineering task. The Pod uses the `gvisor` RuntimeClass (`runsc`), runs as non-root, drops Linux
capabilities, applies `RuntimeDefault` seccomp, and has no service-account token.

The worker gets only that task’s self-contained checkout and its twin’s Claude session state. A
NetworkPolicy limits outbound traffic to DNS and public HTTP(S), blocking cluster, private, and
metadata ranges. Before work starts, a fail-closed check verifies the orchestrator, Postgres, and
metadata endpoints are unreachable. The one-shot Secret with the Claude token is deleted when the
Pod exits; code-host credentials stay in the orchestrator.

The sandbox prepares work—it doesn’t push changes. Results return to the orchestrator’s governance
layer, where human approval remains the gate for external actions.

This is one way I’m exploring practical defense-in-depth for AI engineering workers on Kubernetes:
isolate each run, limit what it can access, and keep the final decision with a person.

#Kubernetes #gVisor #AIEngineering #CloudNative #HumanInTheLoop
