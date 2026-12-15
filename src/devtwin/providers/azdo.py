"""Azure DevOps: a webhook-driven channel (work-item / PR comments) and a code host (draft PRs).

Settings (shared by both classes):
  organization:   https://dev.azure.com/<org>
  project:        default project
  pat_file:       file with a PAT (optional; otherwise the ambient ``az login`` identity is used)
  owner_aliases:  extra strings that count as a mention of the owner (display name, alias)
  mcp_domains:    domains exposed read-only to the worker (default core work work-items repositories search)
  mcp_version:    @azure-devops/mcp version (default pinned)
  poll:           true to poll for work items newly assigned to the owner (no webhook endpoint needed)
  poll_interval:  seconds between polls (default 30)
  poll_lookback_minutes: on start, also pick up items assigned this recently (default 10). Items the devtwin
                  finished carry the ``devtwin-handled`` tag and are never re-polled, even after a DB reset.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import re
import tempfile
from collections import OrderedDict
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from devtwin.audit import audit
from devtwin.config import RepoSpec
from devtwin.domain import (
    ActionKind,
    ConversationKind,
    InboundEvent,
    OutboundMessage,
    ProposedAction,
    thread_key,
)
from devtwin.execution.conflicts import check_proposal, publication_lock
from devtwin.providers.base import ChannelProvider, CodeHostProvider, run_cmd

log = logging.getLogger(__name__)
ADO_RESOURCE = "499b84ac-1321-427f-aa17-267ca6975798"  # Azure DevOps AAD resource id
MCP_VERSION = "2.11.0"
HANDLED_TAG = "devtwin-handled"
_TAG = re.compile(r"<[^>]+>")
_SEEN_MAX = 10_000


def _wiql_quote(value: str) -> str:
    """Escape single quotes for WIQL string literals."""
    return "'" + value.replace("'", "''") + "'"


class _AzdoMixin:
    settings: dict[str, Any]

    @property
    def org(self) -> str:
        return self.settings["organization"].rstrip("/")

    @property
    def project(self) -> str:
        return self.settings.get("project", "")

    def _pat(self) -> str | None:
        if f := self.settings.get("pat_file"):
            return Path(f).expanduser().read_text().strip()
        return None

    @property
    def env(self) -> dict[str, str]:
        pat = self._pat()
        return {"AZURE_DEVOPS_EXT_PAT": pat} if pat else {}

    async def az(self, *args: str, timeout: float = 90) -> Any:
        out = await run_cmd(["az", *args, "--org", self.org, "--detect", "false", "-o", "json"], env=self.env, timeout=timeout)
        return json.loads(out) if out.strip() else {}

    async def invoke(self, area: str, resource: str, route: dict[str, Any], body: dict | None,
                     method: str = "POST") -> Any:
        route_args = [f"{k}={v}" for k, v in route.items()]
        cmd = ["devops", "invoke", "--area", area, "--resource", resource, "--http-method", method,
               "--api-version", "7.1", "--route-parameters", *route_args]
        if body is None:
            return await self.az(*cmd)
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=True) as fh:
            json.dump(body, fh)
            fh.flush()
            return await self.az(*cmd, "--in-file", fh.name)

    async def git_auth_env(self) -> dict[str, str]:
        """Auth header for git, passed via GIT_CONFIG_* env so it never appears in argv or .git/config."""
        if pat := self._pat():
            header = "Authorization: Basic " + base64.b64encode(f":{pat}".encode()).decode()
        else:
            tok = json.loads(await run_cmd(
                ["az", "account", "get-access-token", "--resource", ADO_RESOURCE, "-o", "json"], timeout=30
            ))["accessToken"]
            header = f"Authorization: Bearer {tok}"
        return {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader", "GIT_CONFIG_VALUE_0": header}


def _email(identity: Any) -> str:
    if isinstance(identity, dict):
        return (identity.get("uniqueName") or identity.get("mailAddress") or "").lower()
    if isinstance(identity, str):  # "Display Name <email>"
        m = re.search(r"<([^>]+)>", identity)
        return (m.group(1) if m else identity).lower()
    return ""


class AzureDevOpsChannel(_AzdoMixin, ChannelProvider):
    name = "azdo"

    def _webhook_secret(self, fallback_secret: str = "") -> str:
        if f := self.settings.get("webhook_secret_file"):
            try:
                return Path(f).expanduser().read_text().strip()
            except OSError:
                return ""
        return str(self.settings.get("webhook_secret") or fallback_secret or "")

    def verify_webhook(self, headers: Mapping[str, str], raw: bytes, fallback_secret: str = "") -> bool:
        expected = self._webhook_secret(fallback_secret)
        if not expected:
            return False
        auth = ""
        for k, v in headers.items():
            if k.lower() == "authorization":
                auth = v
                break
        if not auth or not auth.lower().startswith("basic "):
            return False
        try:
            _, _, pw = base64.b64decode(auth[6:]).decode().partition(":")
        except Exception:
            return False
        return hmac.compare_digest(pw, expected)

    def _mentions(self, text: str, *identities: Any) -> bool:
        owner = self.devtwin.owner_email.lower()
        if any(_email(i) == owner for i in identities):
            return True
        aliases = [owner, *[a.lower() for a in self.settings.get("owner_aliases", [])]]
        low = text.lower()
        return any(a and a in low for a in aliases)

    def parse_webhook(self, headers: Mapping[str, str], body: dict[str, Any]) -> list[InboundEvent]:
        et = body.get("eventType", "")
        res = body.get("resource") or {}
        common = {"event_id": str(body.get("id") or body.get("notificationId") or ""),
                  "devtwin_id": self.devtwin.id, "provider": self.ctx.instance}
        project = ((body.get("resourceContainers") or {}).get("project") or {}).get("id", self.project)

        if et in ("workitem.updated", "workitem.commented", "workitem.created"):
            wid = res.get("workItemId") or res.get("id")
            fields = (res.get("revision") or {}).get("fields") or res.get("fields") or {}
            changed = res.get("fields") or {}
            history = fields.get("System.History") or (changed.get("System.History") or {}).get("newValue", "")
            text = _TAG.sub("", history or fields.get("System.Title", "")).strip()
            sender = res.get("revisedBy") or fields.get("System.ChangedBy")
            assigned = fields.get("System.AssignedTo")
            return [InboundEvent(
                **common, thread_id=thread_key(self.devtwin.id, "azdo", "wi", str(wid)),
                conversation=ConversationKind.WORK_ITEM, target=f"{project}/{wid}", reply_ref=str(wid),
                sender_id=_email(sender), sender_display=str(sender),
                text=f"[{et}] {fields.get('System.Title', '')}\n{text}".strip(),
                mentions_owner=self._mentions(text, assigned),
                raw={"event_type": et, "work_item_id": wid, "project": project},
            )]

        if et in ("git.pullrequest.created", "ms.vss-code.git-pullrequest-comment-event"):
            pr = res.get("pullRequest") or res
            repo_id = (pr.get("repository") or {}).get("id", "")
            pr_id = str(pr.get("pullRequestId", ""))
            if et == "git.pullrequest.created":
                sender, text, reply = pr.get("createdBy"), f"{pr.get('title', '')}\n{pr.get('description', '')}", ""
            else:
                c = res.get("comment") or {}
                sender, text = c.get("author"), c.get("content", "")
                href = ((c.get("_links") or {}).get("threads") or {}).get("href", "")
                reply = href.rstrip("/").rsplit("/", 1)[-1] if href else ""
            reviewers = [r for r in pr.get("reviewers", [])]
            return [InboundEvent(
                **common, thread_id=thread_key(self.devtwin.id, "azdo", "pr", repo_id, pr_id),
                conversation=ConversationKind.PULL_REQUEST, target=f"{project}/{repo_id}/{pr_id}",
                reply_ref=reply, sender_id=_email(sender), sender_display=str((sender or {}).get("displayName", "")),
                text=f"[{et}] {text}".strip(), mentions_owner=self._mentions(text, *reviewers),
                raw={"event_type": et, "repo_id": repo_id, "pr_id": pr_id, "project": project},
            )]
        return []

    def work_item_event(self, wi: dict[str, Any], *, reason: str) -> InboundEvent:
        f = wi.get("fields") or {}
        wid = wi["id"]
        desc = _TAG.sub(" ", f.get("System.Description") or "").strip()
        accept = _TAG.sub(" ", f.get("Microsoft.VSTS.Common.AcceptanceCriteria") or "").strip()
        sender = f.get("System.ChangedBy") or f.get("System.CreatedBy")
        text = (f"[{f.get('System.WorkItemType', 'Work item')} #{wid} {reason}] {f.get('System.Title', '')}\n"
                f"{desc}" + (f"\nAcceptance criteria: {accept}" if accept else ""))
        project = f.get("System.TeamProject", self.project)
        return InboundEvent(
            event_id=f"wi-{wid}-{reason}-rev{wi.get('rev', 0)}", devtwin_id=self.devtwin.id, provider=self.ctx.instance,
            thread_id=thread_key(self.devtwin.id, "azdo", "wi", str(wid)), conversation=ConversationKind.WORK_ITEM,
            target=f"{project}/{wid}", reply_ref=str(wid), sender_id=_email(sender),
            sender_display=str((sender or {}).get("displayName", "") if isinstance(sender, dict) else sender or ""),
            text=text.strip(), mentions_owner=self._mentions(text, f.get("System.AssignedTo")) or True,
            raw={"work_item_id": wid, "project": project, "type": f.get("System.WorkItemType"),
                 "url": f"{self.org}/{project}/_workitems/edit/{wid}"},
        )

    async def events(self) -> AsyncIterator[InboundEvent]:
        """Work-item poller (the design doc's "AzDO Poller"): no public webhook endpoint required.
        Emits once per work item that becomes assigned to the owner after the devtwin started."""
        if not self.settings.get("poll", False):
            return
        interval = float(self.settings.get("poll_interval", 30))
        states = self.settings.get("active_states", ["New", "To Do", "Active", "Proposed", "Approved", "Committed"])
        wiql = self.settings.get("poll_wiql") or (
            # NB: the @project macro silently matches nothing through `az boards query`; name it explicitly.
            f"SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = {_wiql_quote(self.project)} "
            "AND [System.AssignedTo] = @Me AND [System.ChangedDate] >= @Today - 1 "
            f"AND [System.State] IN ({', '.join(_wiql_quote(str(x)) for x in states)}) "
            f"AND NOT [System.Tags] CONTAINS {_wiql_quote(HANDLED_TAG)} ORDER BY [System.ChangedDate] DESC")
        # Look back a little so items created while the pod was restarting are not missed; re-emits are
        # harmless because event ids are stable and the supervisor's ledger drops duplicates.
        saved_cursor = await self._load_cursor("wi_since")
        if saved_cursor:
            started = datetime.fromisoformat(saved_cursor.replace("Z", "+00:00"))
        else:
            started = datetime.now(UTC) - timedelta(minutes=float(self.settings.get("poll_lookback_minutes", 10)))
        seen: OrderedDict[int, None] = OrderedDict()
        audit("ingest.azdo.polling", devtwin_id=self.devtwin.id, project=self.project, interval=interval)
        while True:
            try:
                rows = await self.az("boards", "query", "--project", self.project, "--wiql", wiql)
                max_changed = started
                for row in rows or []:
                    wid = int(row["id"])
                    if wid in seen:
                        continue
                    seen[wid] = None
                    if len(seen) > _SEEN_MAX:
                        seen.popitem(last=False)
                    wi = await self.az("boards", "work-item", "show", "--id", str(wid))
                    changed = (wi.get("fields") or {}).get("System.ChangedDate", "")
                    changed_dt = datetime.fromisoformat(changed.replace("Z", "+00:00")) if changed else None
                    if changed_dt and changed_dt < started:
                        continue  # pre-existing assignment: not a new request
                    if changed_dt and changed_dt > max_changed:
                        max_changed = changed_dt
                    audit("ingest.azdo.work_item", devtwin_id=self.devtwin.id, work_item_id=wid)
                    yield self.work_item_event(wi, reason="assigned")
                if max_changed > started:
                    started = max_changed
                    await self._save_cursor("wi_since", started.isoformat())
            except Exception as e:  # keep polling through transient API/auth hiccups
                log.warning("azdo poll failed: %s", e)
            await asyncio.sleep(interval)

    async def send(self, msg: OutboundMessage) -> dict[str, Any]:
        parts = msg.target.split("/")
        if len(parts) == 2:  # work item discussion comment
            _, wid = parts
            res = await self.az("boards", "work-item", "update", "--id", wid, "--discussion", msg.text)
            return {"work_item_id": res.get("id"), "rev": res.get("rev")}
        project, repo_id, pr_id = parts
        route = {"project": project, "repositoryId": repo_id, "pullRequestId": pr_id}
        if msg.reply_ref:
            res = await self.invoke("git", "pullRequestThreadComments", {**route, "threadId": msg.reply_ref},
                                    {"content": msg.text, "commentType": 1})
        else:
            res = await self.invoke("git", "pullRequestThreads", route,
                                    {"comments": [{"content": msg.text, "commentType": 1}], "status": 1})
        return {"id": res.get("id")}

    async def notify_owner(self, text: str) -> dict[str, Any]:
        raise NotImplementedError("Azure DevOps has no private owner channel; use a chat command_channel")

    async def mark_handled(self, target: str) -> None:
        """Tag a finished work item so the poller never picks it up again (durable across DB resets)."""
        parts = target.split("/")
        if len(parts) != 2:
            return
        wi = await self.az("boards", "work-item", "show", "--id", parts[1])
        tags = [t.strip() for t in ((wi.get("fields") or {}).get("System.Tags") or "").split(";") if t.strip()]
        if HANDLED_TAG not in tags:
            await self.az("boards", "work-item", "update", "--id", parts[1],
                          "--fields", f"System.Tags={'; '.join([*tags, HANDLED_TAG])}")

    async def health(self) -> bool:
        try:
            await self.az("devops", "project", "list", "--top", "1", timeout=30)
            return True
        except Exception:
            return False


class AzureDevOpsCodeHost(_AzdoMixin, CodeHostProvider):
    name = "azdo"

    def _repo_name(self, repo: RepoSpec) -> str:
        return repo.url.rstrip("/").rsplit("/_git/", 1)[-1] if "/_git/" in repo.url else repo.name

    async def _active_peers(self, repo: RepoSpec, target: str, branch: str) -> list[str]:
        peers = []
        size = 100
        offset = 0
        while True:
            page = await self.az(
                "repos", "pr", "list", "--status", "active", "--repository", self._repo_name(repo),
                "--project", self.project, "--target-branch", target, "--skip", str(offset), "--top", str(size),
            )
            if not isinstance(page, list):
                raise ValueError("Unexpected response listing active pull requests")
            for pr in page:
                source = pr["sourceRefName"].removeprefix("refs/heads/")
                if source.startswith("devtwin/") and source != branch and not pr.get("forkSource"):
                    peers.append(source)
            if len(page) < size:
                return peers
            offset += len(page)

    async def create_draft_pr(self, repo: RepoSpec, worktree: Path, branch: str, title: str,
                              body: str, work_items: list[str] | None = None) -> dict[str, Any]:
        env = await self.git_auth_env()
        target = repo.base_ref.removeprefix("origin/").removeprefix("refs/heads/")
        async with publication_lock(repo.url, target):
            peers = await self._active_peers(repo, target, branch)
            head = await check_proposal(worktree, repo.url, target, peers, env)
            await run_cmd(["git", "push", repo.url, f"{head}:refs/heads/{branch}"],
                          cwd=worktree, env=env, timeout=180)
            pr = await self.az(
                "repos", "pr", "create", "--draft", "true", "--repository", self._repo_name(repo),
                "--project", self.settings.get("project", ""), "--source-branch", branch,
                "--target-branch", target, "--title", title[:400], "--description", body[:4000],
                *(["--work-items", *work_items] if work_items else []),
            )
        pid = pr.get("pullRequestId")
        url = f"{self.org}/{self.project}/_git/{self._repo_name(repo)}/pullrequest/{pid}"
        return {"url": url, "id": pid}

    async def apply_action(self, action: ProposedAction) -> dict[str, Any]:
        if action.kind != ActionKind.UPDATE_WORK_ITEM:
            raise ValueError(f"azdo cannot apply {action.kind}")
        p = action.params
        args = ["boards", "work-item", "update", "--id", str(p["id"])]
        if s := p.get("state"):
            args += ["--state", s]
        if action.body:
            args += ["--discussion", action.body]
        if fields := p.get("fields"):
            args += ["--fields", *[f"{k}={v}" for k, v in fields.items()]]
        res = await self.az(*args)
        return {"id": res.get("id"), "rev": res.get("rev")}

    def mcp_servers(self) -> dict[str, Any]:
        org_name = self.org.rsplit("/", 1)[-1]
        domains = self.settings.get("mcp_domains", ["core", "work", "work-items", "repositories", "search"])
        auth = "pat" if self._pat() else "azcli"
        pat = self._pat()
        server: dict[str, Any] = {
            "type": "stdio", "command": "npx",
            "args": ["-y", f"@azure-devops/mcp@{self.settings.get('mcp_version', MCP_VERSION)}", org_name,
                     "--authentication", auth, "-d", *domains],
        }
        if pat:  # scoped to the MCP server process only — never in the agent's (Bash-visible) env
            server["env"] = {"PERSONAL_ACCESS_TOKEN": base64.b64encode(f":{pat}".encode()).decode()}
        return {"ado": server}
