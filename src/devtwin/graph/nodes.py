"""Graph nodes. Each is an async method on ``Nodes`` so dependencies come from one ``Services`` object.

Side effects are split from ``interrupt()``: ``request_approval`` notifies the owner (and is
checkpointed), then ``hitl_gate`` pauses. Because LangGraph re-executes an interrupted node from its
start on resume, keeping the notification in its own node avoids duplicate DMs.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage
from langgraph.types import interrupt
from pydantic import ValidationError

from devtwin.audit import audit
from devtwin.domain import (
    ActionKind,
    Episode,
    InboundEvent,
    OutboundMessage,
    ProposedAction,
    Risk,
    TaskRecord,
)
from devtwin.execution.conflicts import MergeConflict
from devtwin.execution.worker_bridge import WorkerRequest
from devtwin.graph import prompts
from devtwin.graph.governance import decide
from devtwin.graph.state import DevTwinState
from devtwin.runtime.services import DevTwinContext, Services


def approx_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def _msg_text(m: Any) -> str:
    return m.content if isinstance(m.content, str) else json.dumps(m.content)


def _latest_request_summary(state: DevTwinState) -> str:
    for m in reversed(state.get("messages", [])):
        if isinstance(m, HumanMessage):
            plain = m.additional_kwargs.get("plain") if hasattr(m, "additional_kwargs") else None
            text = str(plain or _msg_text(m)).strip()
            return text[:500]
    return ""


def _build_task_record(
    state: DevTwinState,
    *,
    outcome: str,
    pr_url: str = "",
    reply_summary: str = "",
) -> TaskRecord:
    ep = state.get("episode") or {}
    return TaskRecord(
        thread_id=state["thread_id"],
        devtwin_id=state["devtwin_id"],
        intent=state.get("intent") or "unknown",
        source=state["source"],
        target=state["target_space_or_repo"],
        repo=state.get("repo") or "",
        sender=state.get("sender_email") or "",
        request_summary=_latest_request_summary(state),
        outcome=outcome,
        reply_summary=(reply_summary or "")[:500],
        pr_url=pr_url,
        diff_stat=(state.get("git_diff_stat") or "")[:500],
        problem=str(ep.get("problem") or ""),
        root_cause=str(ep.get("root_cause") or ""),
        resolution=str(ep.get("resolution") or ""),
    )


class Nodes:
    def __init__(self, svc: Services):
        self.svc = svc

    def _devtwin(self, state: DevTwinState) -> DevTwinContext:
        return self.svc.devtwin(state["devtwin_id"])

    def _corr(self, state: DevTwinState) -> dict[str, Any]:
        return {"devtwin_id": state["devtwin_id"], "thread_id": state["thread_id"],
                "claude_session_id": state.get("claude_session_id")}

    # 1 ------------------------------------------------------------------------------------------
    async def sanitize_and_hydrate(self, state: DevTwinState) -> dict[str, Any]:
        ev = InboundEvent.model_validate(state["inbound"])
        tc = self.svc.devtwin(ev.devtwin_id)
        env = getattr(tc.channels.get(ev.provider), "env", None)
        s = await self.svc.sanitizer.sanitize(ev.text, env=env)
        audit("graph.sanitize", findings=s.findings, blocked=s.blocked, **self._corr(state))
        # Session id survives pod restarts via the checkpoint; a mid-run crash is covered by the
        # sessions namespace written as soon as the worker reports it.
        sid = state.get("claude_session_id")
        if not sid:
            item = await self.svc.store.aget(("devtwin", ev.devtwin_id, "sessions"), ev.thread_id)
            sid = item.value.get("session_id") if item else None
        return {
            "messages": [HumanMessage(content=s.text, name=(ev.sender_display or ev.sender_id)[:64] or None,
                                      additional_kwargs={"plain": s.plain, "sender": ev.sender_id})],
            "claude_session_id": sid,
            "sanitizer_findings": s.findings,
            # per-turn resets
            "intent": "ignore" if s.blocked else state.get("intent", "ignore"),
            "draft_reply": None, "proposed_actions": [], "episode": None, "learned_facts": [],
            "approval": None,
            "git_diff_stat": None, "outcome": "blocked" if s.blocked else "",
            "cost_usd": 0.0,
        }

    def after_sanitize(self, state: DevTwinState) -> str:
        return "end" if state.get("outcome") == "blocked" else "retrieve_ltm_rag"

    # 2 ------------------------------------------------------------------------------------------
    async def retrieve_ltm_rag(self, state: DevTwinState) -> dict[str, Any]:
        tc = self._devtwin(state)
        query = state["messages"][-1].additional_kwargs.get("plain") or _msg_text(state["messages"][-1])
        sem = await self.svc.memory.recall_semantic(tc.profile, query)
        epi = await self.svc.memory.recall_episodic(tc.profile, tc.team, query)
        tasks = await self.svc.memory.recall_tasks(tc.profile, tc.team, query)
        audit("graph.rag", semantic=len(sem), episodic=len(epi), tasks=len(tasks),
              top=sem[0].score if sem else 0, **self._corr(state))
        return {
            "semantic_memories": [r.text for r in sem],
            "episodic_memories": [r.text for r in epi],
            "task_memories": [r.text for r in tasks],
            "top_semantic_score": sem[0].score if sem else 0.0,
        }

    # 3 ------------------------------------------------------------------------------------------
    async def compact_stm(self, state: DevTwinState) -> dict[str, Any]:
        tc = self._devtwin(state)
        r = tc.profile.retrieval
        msgs = state["messages"]
        total = sum(approx_tokens(_msg_text(m)) for m in msgs)
        if total <= r.stm_token_limit or len(msgs) <= r.stm_keep_last:
            return {}
        old = msgs[: -r.stm_keep_last]
        transcript = "\n".join(f"{getattr(m, 'name', None) or m.type}: {_msg_text(m)}" for m in old)
        out = await self.svc.llm.structured(
            "summarize", prompts.SUMMARY_SYSTEM,
            f"Existing summary:\n{state.get('rolling_summary', '')}\n\nNew turns:\n{transcript}",
            prompts.SUMMARY_SCHEMA, token_file=tc.token_file(self.svc.settings))
        audit("graph.compact", removed=len(old), tokens_before=total, **self._corr(state))
        return {"rolling_summary": out["summary"], "messages": [RemoveMessage(id=m.id) for m in old]}

    # 4 ------------------------------------------------------------------------------------------
    async def triage_router(self, state: DevTwinState) -> dict[str, Any]:
        tc = self._devtwin(state)
        ev = InboundEvent.model_validate(state["inbound"])
        p = tc.profile
        owned = [s.lower() for s in p.governance.owned_services]
        directed = ev.mentions_owner or any(s in ev.text.lower() for s in owned)
        if not directed and ev.conversation.value == "group":
            audit("graph.triage", intent="ignore", reason="not directed (prefilter)", **self._corr(state))
            return {"intent": "ignore", "risk_level": "low", "outcome": "ignored"}
        prompt = (
            f"directed_at_owner: {str(directed).lower()}\nconversation: {ev.conversation.value}\n"
            f"sender: {ev.sender_id}\nknown repos: {[r.name for r in p.repos]}\n"
            f"owned services: {p.governance.owned_services}\n\n"
            f"{prompts.memory_block(state.get('semantic_memories', []), state.get('episodic_memories', []), state.get('rolling_summary', ''), state.get('task_memories', []))}"
            f"\n\nLatest message:\n{_msg_text(state['messages'][-1])}"
        )
        out = await self.svc.llm.structured(
            "triage", prompts.TRIAGE_SYSTEM.format(name=p.display_name or p.id, email=p.owner_email), prompt,
            prompts.TRIAGE_SCHEMA, token_file=tc.token_file(self.svc.settings))
        intent = out.get("intent", "ignore")
        risk_level = out.get("risk_level", "medium")
        channel_repo = getattr(tc.channels[ev.provider], "repo_name", None)
        requested_repo = out.get("repo") or ""
        if channel_repo:
            repo = channel_repo
        elif requested_repo and p.repo(requested_repo):
            repo = requested_repo
        elif len(p.repos) == 1:
            repo = p.repos[0].name
        else:
            repo = None
        if intent == "deep_engineering" and not repo:
            intent = "quick_reply"
            risk_level = Risk.max(risk_level, Risk.MEDIUM).value
            audit("graph.triage.ambiguous_repo", requested_repo=requested_repo or None,
                  known_repos=[r.name for r in p.repos], **self._corr(state))
        audit("graph.triage", intent=intent, risk=risk_level, reason=out.get("reason"),
              repo=repo, **self._corr(state))
        return {"intent": intent, "risk_level": risk_level, "repo": repo,
                "outcome": "ignored" if intent == "ignore" else ""}

    def route_intent(self, state: DevTwinState) -> str:
        return {"ignore": "end", "quick_reply": "draft_quick_reply",
                "deep_engineering": "execute_claude_sdk"}[state.get("intent", "ignore")]

    # 5a -----------------------------------------------------------------------------------------
    async def draft_quick_reply(self, state: DevTwinState) -> dict[str, Any]:
        tc = self._devtwin(state)
        p = tc.profile
        prompt = (f"{prompts.memory_block(state.get('semantic_memories', []), state.get('episodic_memories', []), state.get('rolling_summary', ''), state.get('task_memories', []))}"
                  f"\n\nMessage to answer:\n{_msg_text(state['messages'][-1])}")
        out = await self.svc.llm.structured(
            "quick_reply", prompts.QUICK_SYSTEM.format(name=p.display_name or p.id, email=p.owner_email), prompt,
            prompts.QUICK_SCHEMA, token_file=tc.token_file(self.svc.settings))
        risk = state.get("risk_level", "low")
        if float(out.get("confidence", 0)) < 0.5:
            risk = Risk.max(risk, "medium").value
        return {"draft_reply": out["reply"], "risk_level": risk}

    # 5b -----------------------------------------------------------------------------------------
    async def execute_claude_sdk(self, state: DevTwinState) -> dict[str, Any]:
        tc = self._devtwin(state)
        p = tc.profile
        repo = p.repo(state.get("repo") or "")
        assert repo, "deep_engineering requires a repo"
        host = tc.codehost_for(repo.name)
        git_env = await host.git_auth_env() if host and hasattr(host, "git_auth_env") else {}
        isolated = getattr(self.svc.bridge, "name", "") in ("gvisor_pod", "agent_sandbox")
        wt = await tc.worktrees.provision(repo, state["thread_id"], env=git_env, standalone=isolated)
        audit("graph.worktree", path=str(wt), repo=repo.name, **self._corr(state))

        sessions_ns = ("devtwin", p.id, "sessions")
        pending: list[str] = []

        def on_session(sid: str) -> None:
            pending.append(sid)

        mcp = host.mcp_servers() if host else {}
        env = dict(p.worker_env)  # credentials for MCP servers live in their own server config, not here
        prompt = (
            f"{prompts.memory_block(state.get('semantic_memories', []), state.get('episodic_memories', []), state.get('rolling_summary', ''), state.get('task_memories', []))}"
            f"\n\nRequest from {state['sender_email']} via {state['source']} ({state['conversation']}):\n"
            f"{_msg_text(state['messages'][-1])}"
        )
        res = await self.svc.bridge.run(
            WorkerRequest(
                mode="engineer", prompt=prompt, cwd=str(wt), resume=state.get("claude_session_id"),
                system=prompts.ENGINEER_SYSTEM.format(name=p.display_name or p.id, email=p.owner_email,
                                                      repo=repo.name),
                max_turns=p.budgets.max_turns, max_budget_usd=p.budgets.max_budget_usd,
                timeout_ms=p.budgets.timeout_ms, output_schema=prompts.ENGINEER_SCHEMA, mcp_servers=mcp, env=env,
                model=self.svc.topology.llm.settings.get("engineer_model"),
            ),
            token_file=tc.token_file(self.svc.settings), correlation=self._corr(state), on_session=on_session,
        )
        sid = res.session_id or (pending[-1] if pending else None)
        if sid:
            await self.svc.store.aput(sessions_ns, state["thread_id"], {"session_id": sid})
        if res.total_cost_usd and hasattr(self.svc.ledger, "record_spend"):
            try:
                await self.svc.ledger.record_spend(p.id, state.get("sender_email", ""), float(res.total_cost_usd))
            except Exception as exc:
                audit("graph.spend_record_failed", error=str(exc), cost_usd=res.total_cost_usd,
                      **self._corr(state))

        out = res.structured_output if isinstance(res.structured_output, dict) else {}
        committed = await tc.worktrees.commit_all(
            wt, out.get("commit_message") or f"devtwin: {state['thread_id']}", p.display_name or p.id, p.owner_email)
        stat = await tc.worktrees.diff_stat(wt, repo.base_ref)
        raw_actions = out.get("proposed_actions")
        actions: list[dict[str, Any]] = []
        invalid_actions = 0
        if isinstance(raw_actions, list):
            for item in raw_actions:
                try:
                    actions.append(ProposedAction.model_validate(item).model_dump(mode="json"))
                except ValidationError as exc:
                    invalid_actions += 1
                    audit("graph.invalid_proposed_action", error=str(exc), raw_action=item, **self._corr(state))
        elif raw_actions is not None:
            invalid_actions += 1
            audit("graph.invalid_proposed_action", error="proposed_actions is not a list",
                  raw_action=raw_actions, **self._corr(state))
        if state["conversation"] == "work_item":
            # The reply is already posted as a comment on this work item; a comment-only update would duplicate it.
            actions = [a for a in actions if not (
                a["kind"] == ActionKind.UPDATE_WORK_ITEM
                and str((a.get("params") or {}).get("id", state["reply_thread_key"])) == state["reply_thread_key"]
                and not {"state", "fields"} & set(a.get("params") or {}))]
        if not committed and not stat:
            actions = [a for a in actions if a["kind"] != ActionKind.CREATE_PR]
        for a in actions:
            if a["kind"] == ActionKind.CREATE_PR:
                a.setdefault("params", {})["repo"] = repo.name
        risk = Risk.max(state.get("risk_level"), out.get("risk_level", "medium"))
        if res.is_error or invalid_actions:
            risk = Risk.HIGH
        draft = out.get("draft_reply") or (
            f"(worker ended with {res.subtype}; no draft produced)" if res.is_error else res.result)
        raw_facts = out.get("learned_facts")
        learned_facts = (
            [str(f).strip() for f in raw_facts if isinstance(f, str) and f.strip()]
            if isinstance(raw_facts, list)
            else []
        )
        return {"claude_session_id": sid, "worktree_path": str(wt), "git_diff_stat": stat, "draft_reply": draft,
                "proposed_actions": actions, "risk_level": risk.value, "episode": out.get("episode"),
                "learned_facts": learned_facts, "cost_usd": res.total_cost_usd}

    # 6 ------------------------------------------------------------------------------------------
    async def governance(self, state: DevTwinState) -> dict[str, Any]:
        p = self._devtwin(state).profile
        flagged = bool({"delimiter_spoof", "injection_phrase", "modelarmor_match"} & set(state.get("sanitizer_findings", [])))
        d = decide(p, intent=state.get("intent", ""), risk=state.get("risk_level", "high"),
                   conversation=state["conversation"], sender=state["sender_email"],
                   target=state["target_space_or_repo"], actions=state.get("proposed_actions", []),
                   top_score=state.get("top_semantic_score", 0.0), flagged=flagged,
                   embedder_provider=self.svc.topology.embedder.provider)
        audit("graph.gate", gate=d.gate, reason=d.reason, risk=state.get("risk_level"), **self._corr(state))
        upd: dict[str, Any] = {"gate": d.gate}
        if d.gate == "bypass":
            upd["approval"] = {"decision": "auto", "reason": d.reason}
            if d.footer and state.get("draft_reply"):
                upd["draft_reply"] = f"{state['draft_reply']}\n\n{d.footer}"
        return upd

    def route_gate(self, state: DevTwinState) -> str:
        return "egress_and_consolidate" if state.get("gate") == "bypass" else "request_approval"

    async def request_approval(self, state: DevTwinState) -> dict[str, Any]:
        tc = self._devtwin(state)
        actions = state.get("proposed_actions", [])
        lines = [
            f"🤖 *Approval needed* — `{state['thread_id']}`",
            f"From {state['sender_email']} in {state['source']}:{state['target_space_or_repo']} "
            f"({state['conversation']}) · intent={state.get('intent')} · risk={state.get('risk_level')}",
            "", "*Draft reply:*", state.get("draft_reply") or "(none)",
        ]
        if actions:
            lines += ["", "*Proposed actions:*"] + [f"• {a['kind']}: {a.get('title', '')}" for a in actions]
        if state.get("git_diff_stat"):
            lines += ["", "*Diff:*", f"```\n{state['git_diff_stat'][-1500:]}\n```"]
        if state.get("cost_usd"):
            lines.append(f"cost ≈ ${state['cost_usd']:.2f}")
        lines += ["", f"Reply `/approve {state['thread_id']}` (optionally followed by edited text) "
                      f"or `/reject {state['thread_id']}`."]
        try:
            await tc.command_channel.notify_owner("\n".join(lines))
        except Exception as e:  # notification failure must not lose the paused task
            audit("hitl.notify_failed", error=str(e), **self._corr(state))
        audit("hitl.requested", **self._corr(state))
        return {}

    async def hitl_gate(self, state: DevTwinState) -> dict[str, Any]:
        decision = interrupt({
            "thread_id": state["thread_id"], "devtwin_id": state["devtwin_id"], "draft_reply": state.get("draft_reply"),
            "proposed_actions": state.get("proposed_actions", []), "risk_level": state.get("risk_level"),
            "git_diff_stat": state.get("git_diff_stat"),
        })
        if isinstance(decision, str):
            decision = {"decision": decision}
        audit("hitl.decision", decision=decision.get("decision"), edited=bool(decision.get("text")),
              **self._corr(state))
        upd: dict[str, Any] = {"approval": decision}
        if decision.get("text"):
            upd["draft_reply"] = decision["text"]
        if decision.get("decision") != "approve":
            upd["outcome"] = "rejected"
        return upd

    def route_decision(self, state: DevTwinState) -> str:
        return "egress_and_consolidate" if (state.get("approval") or {}).get("decision") == "approve" else "finalize"

    # 7 ------------------------------------------------------------------------------------------
    async def egress_and_consolidate(self, state: DevTwinState) -> dict[str, Any]:
        tc = self._devtwin(state)
        p = tc.profile
        led = self.svc.ledger
        base_key = f"{state['thread_id']}:{state['event_id']}"
        receipts: dict[str, Any] = {}
        pr_url = ""

        # Validate the PR before posting any related work-item changes. Keep ledger keys stable.
        actions = enumerate(state.get("proposed_actions", []))
        for i, a in sorted(actions, key=lambda item: item[1]["kind"] != ActionKind.CREATE_PR):
            key = f"{base_key}:action:{i}"
            if done := await led.egress_done(p.id, key):
                receipts[key] = done
                pr_url = pr_url or done.get("url", "")
                continue
            action = ProposedAction.model_validate(a)
            host = tc.codehost_for(action.params.get("repo") or state.get("repo"))
            if not host:
                receipts[key] = {"error": "no code host"}
                continue
            if action.kind == ActionKind.CREATE_PR:
                repo = p.repo(action.params.get("repo") or state.get("repo") or "")
                source = tc.channels[state["source"]]
                linked = ([state["reply_thread_key"]] if state["conversation"] == "work_item"
                          and source.name == host.name else None)
                try:
                    rec = await host.create_draft_pr(
                        repo, Path(state["worktree_path"]), tc.worktrees.branch_for(state["thread_id"]),
                        action.title, action.body, work_items=linked,
                    )
                except MergeConflict as exc:
                    audit("egress.merge_conflict", branch=str(exc), **self._corr(state))
                    await tc.command_channel.notify_owner(
                        f"Draft PR blocked for {state['thread_id']}. Changes conflict with {exc}. "
                        "The checkout is retained. Request a revised proposal in the same thread."
                    )
                    await self.svc.memory.record_task(
                        p,
                        tc.team,
                        _build_task_record(
                            state,
                            outcome="merge_conflict",
                            reply_summary=f"Draft PR blocked by merge conflict with {exc}",
                        ),
                    )
                    return {"outcome": "merge_conflict"}
                pr_url = rec.get("url", "")
            else:
                rec = await host.apply_action(action)
            await led.record_egress(p.id, key, rec)
            audit("egress.action", action_kind=action.kind.value, receipt=rec, **self._corr(state))
            receipts[key] = rec

        reply = state.get("draft_reply")
        msgs: list[Any] = []
        if reply:
            if pr_url and pr_url not in reply:
                reply = f"{reply}\n\nDraft PR: {pr_url}"
            key = f"{base_key}:reply"
            if not await led.egress_done(p.id, key):
                ch = tc.channels[state["source"]]
                rec = await ch.send(OutboundMessage(provider=state["source"], target=state["target_space_or_repo"],
                                                    reply_ref=state["reply_thread_key"], text=reply,
                                                    thread_id=state["thread_id"]))
                await led.record_egress(p.id, key, rec)
                audit("egress.reply", receipt=rec, **self._corr(state))
            msgs.append(AIMessage(content=reply, name=p.id))

        src = tc.channels.get(state["source"])
        if hasattr(src, "mark_handled"):
            try:
                await src.mark_handled(state["target_space_or_repo"])
            except Exception as e:
                audit("egress.mark_handled_failed", error=str(e), **self._corr(state))

        # Status update in the owner's command channel for work that didn't originate there
        # (e.g. a work item handled from Azure DevOps shows up as a summary in the chat space).
        origin_is_cmd = state["source"] == p.command_channel and state["target_space_or_repo"] == p.self_dm_target
        key = f"{base_key}:announce"
        if not origin_is_cmd and not await led.egress_done(p.id, key):
            lines = [f"✅ *Done* — `{state['thread_id']}` ({state['source']}:{state['target_space_or_repo']})"]
            if pr_url:
                lines.append(f"Draft PR: {pr_url}")
            if state.get("git_diff_stat"):
                lines.append(f"```\n{state['git_diff_stat'].splitlines()[-1].strip()}\n```")
            if reply:
                lines += ["", "Posted reply:", reply[:1500]]
            try:
                rec = await tc.command_channel.notify_owner("\n".join(lines))
                await led.record_egress(p.id, key, rec)
            except Exception as e:
                audit("egress.announce_failed", error=str(e), **self._corr(state))

        if state.get("intent") == "deep_engineering":
            ep = state.get("episode") or {}
            if ep.get("problem"):
                await self.svc.memory.record_episode(p, tc.team, Episode(**{**ep, "pr_url": pr_url}),
                                                     state["thread_id"])
        facts = state.get("learned_facts") or []
        if facts:
            await self.svc.memory.remember_facts(p, facts, scope=state.get("repo") or "global", source="task")
        await self.svc.memory.record_task(
            p,
            tc.team,
            _build_task_record(state, outcome="sent", pr_url=pr_url, reply_summary=reply or ""),
        )
        return {"messages": msgs, "outcome": "sent"}

    async def finalize(self, state: DevTwinState) -> dict[str, Any]:
        tc = self._devtwin(state)
        if state.get("outcome") == "rejected":
            approval = state.get("approval") or {}
            reason = str(approval.get("reason") or "").strip()
            reply_summary = f"Rejected: {reason}" if reason else "Rejected by owner"
            await self.svc.memory.record_task(
                tc.profile,
                tc.team,
                _build_task_record(state, outcome="rejected", reply_summary=reply_summary),
            )
        # Terminal without a PR: the worktree is no longer needed.
        has_pr = any(a["kind"] == ActionKind.CREATE_PR for a in state.get("proposed_actions", []))
        if state.get("worktree_path") and (state.get("outcome") == "rejected" or not has_pr):
            await tc.worktrees.remove(state["thread_id"])
        audit("graph.done", outcome=state.get("outcome") or "done", **self._corr(state))
        return {"inbound": None}
