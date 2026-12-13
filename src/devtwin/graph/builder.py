from __future__ import annotations

from langgraph.graph import END, START, StateGraph

from devtwin.graph.nodes import Nodes
from devtwin.graph.state import DevTwinState
from devtwin.runtime.services import Services


def build_graph(svc: Services):
    n = Nodes(svc)
    g = StateGraph(DevTwinState)
    g.add_node("sanitize_and_hydrate", n.sanitize_and_hydrate)
    g.add_node("retrieve_ltm_rag", n.retrieve_ltm_rag)
    g.add_node("compact_stm", n.compact_stm)
    g.add_node("triage_router", n.triage_router)
    g.add_node("draft_quick_reply", n.draft_quick_reply)
    g.add_node("execute_claude_sdk", n.execute_claude_sdk)
    g.add_node("governance", n.governance)
    g.add_node("request_approval", n.request_approval)
    g.add_node("hitl_gate", n.hitl_gate)
    g.add_node("egress_and_consolidate", n.egress_and_consolidate)
    g.add_node("finalize", n.finalize)

    g.add_edge(START, "sanitize_and_hydrate")
    g.add_conditional_edges("sanitize_and_hydrate", n.after_sanitize,
                            {"end": "finalize", "retrieve_ltm_rag": "retrieve_ltm_rag"})
    g.add_edge("retrieve_ltm_rag", "compact_stm")
    g.add_edge("compact_stm", "triage_router")
    g.add_conditional_edges("triage_router", n.route_intent, {
        "end": "finalize", "draft_quick_reply": "draft_quick_reply", "execute_claude_sdk": "execute_claude_sdk"})
    g.add_edge("draft_quick_reply", "governance")
    g.add_edge("execute_claude_sdk", "governance")
    g.add_conditional_edges("governance", n.route_gate, {
        "egress_and_consolidate": "egress_and_consolidate", "request_approval": "request_approval"})
    g.add_edge("request_approval", "hitl_gate")
    g.add_conditional_edges("hitl_gate", n.route_decision, {
        "egress_and_consolidate": "egress_and_consolidate", "finalize": "finalize"})
    g.add_edge("egress_and_consolidate", "finalize")
    g.add_edge("finalize", END)
    return g.compile(checkpointer=svc.checkpointer, store=svc.store)
