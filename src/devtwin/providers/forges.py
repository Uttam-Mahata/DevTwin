"""Draft publication for GitHub, GitLab.com and Bitbucket Cloud."""
from __future__ import annotations

import base64
from urllib.parse import quote, urlsplit

from devtwin.execution.conflicts import check_proposal, publication_lock
from devtwin.providers.base import CodeHostProvider, run_cmd
from devtwin.providers.rest import request, secret


class Forge(CodeHostProvider):
    domain: str
    git_user: str

    async def git_auth_env(self):
        pair = f"{self.git_user}:{secret(self.settings)}"
        return {"GIT_CONFIG_COUNT": "1", "GIT_TERMINAL_PROMPT": "0",
                "GIT_CONFIG_KEY_0": f"http.https://{self.domain}/.extraHeader",
                "GIT_CONFIG_VALUE_0": "Authorization: Basic " + base64.b64encode(pair.encode()).decode()}

    def project(self, repo):
        url = urlsplit(repo.url)
        path = url.path.strip("/").removesuffix(".git")
        parts = path.split("/")
        if (url.scheme != "https" or url.netloc != self.domain or url.query or url.fragment
                or len(parts) < 2 or any(part in ("", ".", "..") for part in parts)
                or (self.name != "gitlab" and len(parts) != 2)):
            raise ValueError(f"Expected an HTTPS repository URL on {self.domain}")
        return path

    async def create_draft_pr(self, repo, worktree, branch, title, body, work_items=None):
        project = self.project(repo)
        target = repo.base_ref.removeprefix("origin/").removeprefix("refs/heads/")
        env = await self.git_auth_env()
        async with publication_lock(repo.url, target):
            peers = [b async for b in self.active(project, target) if b.startswith("devtwin/") and b != branch]
            head = await check_proposal(worktree, repo.url, target, peers, env)
            await run_cmd(["git", "push", repo.url, f"{head}:refs/heads/{branch}"],
                          cwd=worktree, env=env, timeout=180)
            return await self.publish(project, branch, target, title, body)

    async def apply_action(self, action):
        raise ValueError(f"{self.name} supports draft publication only. Use the issue channel for replies.")


class GitHubHost(Forge):
    name = "github"
    domain = "github.com"
    git_user = "x-access-token"

    async def api(self, method, project, **kwargs):
        return await request(method, f"https://api.github.com/repos/{project}/pulls",
                             headers={"Authorization": "Bearer " + secret(self.settings)}, **kwargs)

    async def active(self, project, target):
        page = 1
        while True:
            rows = await self.api("GET", project, params={"state": "open", "base": target,
                                                          "per_page": 100, "page": page})
            for row in rows:
                if (row["head"].get("repo") or {}).get("id") == row["base"]["repo"]["id"]:
                    yield row["head"]["ref"]
            if len(rows) < 100:
                return
            page += 1

    async def publish(self, project, branch, target, title, body):
        pr = await self.api("POST", project, json={"head": branch, "base": target, "title": title,
                                                   "body": body, "draft": True})
        return {"id": pr["number"], "url": pr["html_url"]}


class GitLabHost(Forge):
    name = "gitlab"
    domain = "gitlab.com"
    git_user = "oauth2"

    async def api(self, method, project, **kwargs):
        url = f"https://gitlab.com/api/v4/projects/{quote(project, safe='')}/merge_requests"
        return await request(method, url, headers={"PRIVATE-TOKEN": secret(self.settings)}, **kwargs)

    async def active(self, project, target):
        page = 1
        while True:
            rows = await self.api("GET", project, params={"state": "opened", "target_branch": target,
                                                          "per_page": 100, "page": page})
            for row in rows:
                if row["source_project_id"] == row["target_project_id"]:
                    yield row["source_branch"]
            if len(rows) < 100:
                return
            page += 1

    async def publish(self, project, branch, target, title, body):
        pr = await self.api("POST", project, json={"source_branch": branch, "target_branch": target,
                                                   "title": "Draft: " + title.removeprefix("Draft: "),
                                                   "description": body})
        return {"id": pr["iid"], "url": pr["web_url"]}


class BitbucketHost(Forge):
    name = "bitbucket"
    domain = "bitbucket.org"
    git_user = "x-bitbucket-api-token-auth"

    def url(self, project):
        return f"https://api.bitbucket.org/2.0/repositories/{project}/pullrequests"

    def auth(self):
        return self.settings["email"], secret(self.settings)

    async def active(self, project, target):
        url = self.url(project)
        while url:
            if urlsplit(url).scheme != "https" or urlsplit(url).netloc != "api.bitbucket.org":
                raise ValueError("Unexpected Bitbucket pagination host")
            page = await request("GET", url, auth=self.auth())
            for pr in page["values"]:
                source, dest = pr["source"], pr["destination"]
                if (dest["branch"]["name"] == target and source.get("repository")
                        and source["repository"]["uuid"] == dest["repository"]["uuid"]):
                    yield source["branch"]["name"]
            url = page.get("next")

    async def publish(self, project, branch, target, title, body):
        payload = {"title": title, "description": body, "draft": True,
                   "source": {"branch": {"name": branch}}, "destination": {"branch": {"name": target}}}
        pr = await request("POST", self.url(project), auth=self.auth(), json=payload)
        return {"id": pr["id"], "url": pr["links"]["html"]["href"]}
