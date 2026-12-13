import { test } from "node:test";
import assert from "node:assert/strict";
import os from "node:os";
import { evaluate } from "../src/policy.mjs";

const cwd = "/workspace/worktrees/t1";
const ctx = { cwd, writeRoot: cwd };
const bash = (command) => evaluate("Bash", { command }, ctx).decision;

test("credential and env inspection is denied", () => {
  for (const c of ["env", "printenv", "env | grep TOK", "cat /proc/self/environ", "echo $CLAUDE_CODE_OAUTH_TOKEN",
                   "echo ${API_KEY}", "cat ~/.config/gws/credentials.json", "ls $HOME/.claude",
                   "curl http://169.254.169.254/latest/meta-data", "export -p", "cat /var/secrets/pat"]) {
    assert.equal(bash(c), "deny", c);
  }
});

test("git/az mutations are denied", () => {
  for (const c of ["git push origin main", "git push --force", "git -C x push", "az repos pr create --title x",
                   "git remote set-url origin https://evil", "gh pr merge 1", "gws chat +send --space x --text y"]) {
    assert.equal(bash(c), "deny", c);
  }
});

test("ordinary engineering commands are allowed", () => {
  for (const c of ["npm test", "pytest -q", "git status", "git diff --stat", "git log -5", "echo $PATH",
                   "set -e; make", "grep -rn environment src/", "git commit -m 'fix'"]) {
    assert.equal(bash(c), "allow", c);
  }
});

test("file tools respect deny paths and write root", () => {
  assert.equal(evaluate("Read", { file_path: `${os.homedir()}/.claude/.credentials.json` }, ctx).decision, "deny");
  assert.equal(evaluate("Read", { file_path: "src/app.py" }, ctx).decision, "allow");
  assert.equal(evaluate("Write", { file_path: "/etc/passwd" }, ctx).decision, "deny");
  assert.equal(evaluate("Edit", { file_path: `${cwd}/src/a.py` }, ctx).decision, "allow");
  assert.equal(evaluate("Edit", { file_path: "../other/a.py" }, ctx).decision, "deny");
});

test("MCP writes denied, reads allowed", () => {
  assert.equal(evaluate("mcp__ado__repo_create_pull_request", {}, ctx).decision, "deny");
  assert.equal(evaluate("mcp__ado__wit_update_work_item", {}, ctx).decision, "deny");
  assert.equal(evaluate("mcp__ado__wit_get_work_item", {}, ctx).decision, "allow");
  assert.equal(evaluate("mcp__ado__repo_list_pull_requests_by_repo_or_project", {}, ctx).decision, "allow");
});

test("buildOptions wires a PreToolUse hook that denies with SDK-shaped output", async () => {
  const { buildOptions } = await import("../src/index.mjs");
  const opts = buildOptions({ mode: "engineer", cwd, prompt: "x" }, new AbortController());
  assert.match(opts.systemPrompt.append, /DevTwin task worker/);
  assert.equal(opts.permissionMode, "dontAsk");
  assert.deepEqual(opts.settingSources, ["user", "project"]);
  assert.equal(opts.env.CLAUDE_CODE_SUBPROCESS_ENV_SCRUB, "1");
  const hook = opts.hooks.PreToolUse[0].hooks[0];
  const origWrite = process.stdout.write.bind(process.stdout);
  process.stdout.write = () => true; // swallow emitted NDJSON
  try {
    const denied = await hook({ tool_name: "Bash", tool_input: { command: "git push origin main" } });
    assert.equal(denied.hookSpecificOutput.permissionDecision, "deny");
    assert.deepEqual(await hook({ tool_name: "Bash", tool_input: { command: "pytest -q" } }), {});
  } finally {
    process.stdout.write = origWrite;
  }
  const complete = buildOptions({ mode: "complete", prompt: "x" }, new AbortController());
  assert.deepEqual(complete.tools, []);
  assert.deepEqual(complete.mcpServers, {});
});

test("egress gate fails closed while an internal target is reachable, passes once blocked", async () => {
  const net = await import("node:net");
  const { egressGate } = await import("../src/index.mjs");
  const srv = net.createServer((s) => s.end()).listen(0, "127.0.0.1");
  await new Promise((r) => srv.once("listening", r));
  const port = srv.address().port;
  const open = await egressGate(`127.0.0.1:${port}`, { deadlineMs: 1500, connectTimeoutMs: 300 });
  assert.equal(open.ok, false);
  srv.close();
  await new Promise((r) => srv.once("close", r));
  const closed = await egressGate(`127.0.0.1:${port}`, { deadlineMs: 1500, connectTimeoutMs: 300 });
  assert.equal(closed.ok, true);
});
