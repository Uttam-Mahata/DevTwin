"""End-to-end checks against a running k3s deployment (stdlib only; runs on the EC2 host).

Covers: Postgres checkpointing + pgvector store, HITL interrupt/approve, crash resilience (pod killed
while paused), event de-duplication across restarts, the real Claude worker fixing a bug in a git
worktree, draft-PR push to a remote, shared team episodic memory, and devtwin isolation.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request

NS = "devtwin"
K = ["sudo", "k3s", "kubectl", "-n", NS]
TOKEN = os.environ["DEVTWIN_ADMIN_TOKEN"]
PORT = 18080
RUN = time.strftime("%H%M%S")   # unique ids per run: re-runs must not hit the dedup ledger
_pf: subprocess.Popen | None = None
results: list[tuple[str, bool, str]] = []


def sh(*args: str, check: bool = True) -> str:
    return subprocess.run(list(args), check=check, capture_output=True, text=True).stdout


def kexec(cmd: str) -> str:
    return sh(*K, "exec", "devtwin-orchestrator-0", "-c", "orchestrator", "--", "sh", "-c", cmd)


def port_forward() -> None:
    global _pf
    if _pf:
        _pf.kill()
    _pf = subprocess.Popen([*K, "port-forward", "pod/devtwin-orchestrator-0", f"{PORT}:8080"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        try:
            api("GET", "/healthz")
            return
        except Exception:
            time.sleep(1)
    raise RuntimeError("port-forward failed")


def api(method: str, path: str, body: dict | None = None):
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read() or b"null")


def inject(devtwin: str, **ev):
    return api("POST", f"/local/{devtwin}/local/inject", ev)


def state(tid: str):
    return api("GET", f"/admin/threads/{tid}")


def outbox() -> list[dict]:
    raw = kexec("cat /workspace/outbox.jsonl 2>/dev/null || true")
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


def wait_for(pred, timeout=300, every=3, what=""):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            last = pred()
            if last:
                return last
        except Exception as e:  # transient during restarts
            last = e
        time.sleep(every)
    raise TimeoutError(f"timed out waiting for {what}: {last!r}")


def check(name: str, cond: bool, detail: str = "") -> None:
    results.append((name, bool(cond), detail))
    print(f"{'PASS' if cond else 'FAIL'}  {name}  {detail}")


def restart_pod() -> None:
    sh(*K, "delete", "pod", "devtwin-orchestrator-0", "--wait=true")
    sh(*K, "wait", "--for=condition=Ready", "pod/devtwin-orchestrator-0", "--timeout=300s")
    port_forward()


def main() -> int:
    # seed a buggy repo as the "remote"
    kexec("set -e; rm -rf /workspace/e2e && mkdir -p /workspace/e2e/src && cd /workspace/e2e/src && git init -q -b main"
          " && printf 'def add(a, b):\\n    return a - b\\n' > calc.py"
          " && printf 'from calc import add\\n\\ndef test_add():\\n    assert add(2, 3) == 5\\n' > test_calc.py"
          " && git add . && git -c user.name=t -c user.email=t@e commit -qm init"
          " && git clone -q --bare /workspace/e2e/src /workspace/e2e/remote.git && rm -f /workspace/outbox.jsonl")
    port_forward()

    # 1. /remember from the owner's self-DM writes semantic memory (pgvector)
    r = inject("e2e", text="/remember The billing API status page is status.example.com and billing is healthy today",
               sender="owner@e2e.test", target="local/self")
    check("remember command accepted", r["result"] == "remembered", str(r))

    # 2. quick reply -> HITL pause
    q = inject("e2e", text="Hi! What is the billing API status today?", sender="mate@e2e.test",
               conversation="direct", target="local/dm", thread=f"q1-{RUN}", event_id=f"evt-q1-{RUN}")
    tid = q["thread_id"]
    s = wait_for(lambda: (st := state(tid))["next"] == ["hitl_gate"] and st, what="quick reply paused")
    check("quick reply paused for approval (phase 1)", True, s["values"].get("draft_reply", "")[:100])
    check("RAG recalled the remembered fact", any("status.example.com" in m for m in s["values"]["semantic_memories"]))
    notes = [m for m in outbox() if m.get("target") == "local/self" and tid in m.get("text", "")]
    check("owner notified in self-DM", bool(notes))
    check("nothing posted to requester before approval",
          not [m for m in outbox() if m.get("target") == "local/dm"])

    # 3. crash resilience: kill the pod while paused, state must survive in Postgres
    restart_pod()
    s = state(tid)
    check("paused state survives pod restart", s["next"] == ["hitl_gate"])
    d = inject("e2e", text="Hi! What is the billing API status today?", sender="mate@e2e.test",
               conversation="direct", target="local/dm", thread=f"q1-{RUN}", event_id=f"evt-q1-{RUN}")
    check("duplicate event dropped after restart", d["result"] == "duplicate", str(d))

    # 4. approve with an edit
    inject("e2e", text=f"/approve {tid} Billing is healthy — status.example.com", sender="owner@e2e.test",
           target="local/self")
    sent = wait_for(lambda: [m for m in outbox() if m.get("target") == "local/dm"], what="reply egress")
    check("approved (edited) reply sent", sent[-1]["text"] == "Billing is healthy — status.example.com", sent[-1]["text"])

    # 5. devtwin isolation: devtwin e2e2 cannot approve e2e's threads
    x = inject("e2e2", text=f"/approve {tid}", sender="owner2@e2e.test", target="local/self")
    check("cross-devtwin approval forbidden", x["result"] == "forbidden", str(x))

    # 6. deep engineering with the real Claude worker
    e = inject("e2e", text="Bug: add(2, 3) returns -1 and test_calc.py fails. Please fix calc.py and open a PR.",
               sender="mate@e2e.test", thread=f"bug1-{RUN}", event_id=f"evt-bug1-{RUN}")
    etid = e["thread_id"]
    s = wait_for(lambda: (st := state(etid))["next"] == ["hitl_gate"] and st, timeout=420, what="engineering paused")
    v = s["values"]
    stat = v.get("git_diff_stat") or ""
    check("worker produced a diff in the worktree", "calc.py" in stat, stat.splitlines()[-1] if stat else "")
    check("only real changes committed (no sandbox placeholders)", "1 file changed" in stat, stat.replace("\n", " | ")[:200])
    check("claude session id captured", bool(v.get("claude_session_id")))
    check("worker cost within budget", (v.get("cost_usd") or 0) <= 0.5, f"${v.get('cost_usd')}")
    check("PR proposed (not executed) by worker", any(a["kind"] == "create_pr" for a in v.get("proposed_actions", [])),
          json.dumps(v.get("proposed_actions"))[:200])
    inject("e2e", text=f"/approve {etid}", sender="owner@e2e.test", target="local/self")
    prs = wait_for(lambda: [m for m in outbox() if m.get("kind") == "draft_pr"], what="draft PR")
    check("draft PR recorded after approval", bool(prs), prs[-1]["branch"])
    branches = kexec("git -C /workspace/e2e/remote.git branch --list 'devtwin/*'")
    check("branch pushed to remote", "devtwin/" in branches, branches.strip())
    fixed = kexec(f"git -C /workspace/e2e/remote.git show {prs[-1]['branch']}:calc.py")
    check("pushed code contains the fix", "a + b" in fixed, fixed.strip())
    ep = json.loads(kexec("devtwin search-memory team,e2e-team,episodic 2>/dev/null"))
    check("episode stored in shared team memory", len(ep) > 0, (ep[0]["text"] if ep else "")[:120])

    failed = [n for n, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        if _pf:
            _pf.kill()
