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

What would an engineering assistant look like if it could do more than answer questions—but still
asked before taking action?

I'm building an autonomous engineering digital twin that connects Google Chat and Azure DevOps,
uses team context to answer routine questions, and can investigate bugs in an isolated Git worktree.

The architecture separates orchestration from execution: a checkpointed LangGraph pipeline handles
context and triage, while a constrained Claude Agent SDK worker prepares engineering changes. A
deterministic governance layer keeps outward actions behind human approval by default.

The goal: useful automation with clear boundaries around credentials, code changes, and what gets
sent. The system is extensible, multi-twin aware, and has an optional gVisor sandbox for engineering
runs.

I’m exploring how to make AI engineering workflows capable, reviewable, and safe to operate.

#AIEngineering #DeveloperTools #HumanInTheLoop #OpenSource
