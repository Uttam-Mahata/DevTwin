Building DevTwin — a personal AI engineering agent running on Kubernetes

What happens when two AI coding sessions pick up different tickets and change the same line of code?

I ran into that question while building DevTwin. It connects to communication channels, work item trackers, and code repositories (e.g., Google Chat and Azure DevOps).

How it works

DevTwin reads incoming messages and assigned tickets, retrieves relevant project context, and decides whether to draft a reply or investigate the code. For engineering tasks, it works in an isolated Git worktree and prepares a draft pull request. By default, I approve replies and proposed actions before they go out.

Separate worktrees let tickets progress in parallel. Before publishing each PR, DevTwin checks for conflicts with the latest target branch and other active DevTwin PRs. If it finds a conflict, it keeps the checkout and sends me a private message.

I’ve deployed the orchestrator and PostgreSQL on a single-node Kubernetes cluster (k3s) on Amazon EC2. DevTwin uses LangGraph for orchestration, the Claude Agent SDK for coding tasks, and pgvector for memory retrieval.

Next, I’m exploring how to identify dependencies between tickets before the agents start coding.

How does your team handle overlapping changes from parallel coding agents?

https://github.com/Uttam-Mahata/DevTwin

#AgenticAI #Kubernetes #LangGraph #SoftwareEngineering
