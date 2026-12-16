import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { evaluate, pathDenied } from "../src/policy.mjs";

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
  assert.deepEqual(opts.settingSources, ["user"]);
  assert.ok(!opts.settingSources.includes("project"), "must never load untrusted repo project settings");
  assert.equal(opts.env.CLAUDE_CODE_SUBPROCESS_ENV_SCRUB, "1");
  const isolated = buildOptions({ mode: "engineer", cwd, prompt: "x", builtinSandbox: false }, new AbortController());
  assert.deepEqual(isolated.settingSources, []);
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
  assert.deepEqual(complete.settingSources, []);
  assert.equal(complete.env.CLAUDE_CODE_SUBPROCESS_ENV_SCRUB, "0");
});

test("symlink escapes are denied for both existing symlinks and new files under symlinked dirs", () => {
  const base = fs.mkdtempSync(path.join(os.tmpdir(), "devtwin-policy-test-"));
  try {
    const work = path.join(base, "work");
    const outside = path.join(base, "outside");
    const secrets = path.join(base, "secrets");
    fs.mkdirSync(work);
    fs.mkdirSync(outside);
    fs.mkdirSync(secrets);

    const outsideFile = path.join(outside, "target.txt");
    fs.writeFileSync(outsideFile, "outside");
    const secretFile = path.join(secrets, "token.txt");
    fs.writeFileSync(secretFile, "secret");
    const insideFile = path.join(work, "real.txt");
    fs.writeFileSync(insideFile, "inside");

    // Symlink to an existing file outside writeRoot
    fs.symlinkSync(outsideFile, path.join(work, "escape-file"));
    // Symlink to an existing directory outside writeRoot
    fs.symlinkSync(outside, path.join(work, "escape-dir"));
    // Dangling symlink pointing outside writeRoot
    fs.symlinkSync(path.join(outside, "does-not-exist-yet.txt"), path.join(work, "dangling-escape"));
    // Symlink to a denied secret directory/file
    fs.symlinkSync(secretFile, path.join(work, "secret-link"));
    fs.symlinkSync(secrets, path.join(work, "secret-dir-link"));
    // Benign symlink pointing inside writeRoot
    fs.symlinkSync(insideFile, path.join(work, "safe-link"));

    const symCtx = { cwd: work, writeRoot: work, denyPaths: [secrets] };

    // Existing symlink escaping writeRoot
    assert.equal(evaluate("Write", { file_path: "escape-file" }, symCtx).decision, "deny");
    assert.equal(evaluate("Edit", { file_path: path.join(work, "escape-file") }, symCtx).decision, "deny");

    // New file under symlinked dir escaping writeRoot
    assert.equal(evaluate("Write", { file_path: "escape-dir/new.txt" }, symCtx).decision, "deny");
    assert.equal(evaluate("Write", { file_path: "escape-dir/nested/deep/new.txt" }, symCtx).decision, "deny");
    assert.equal(evaluate("Edit", { file_path: path.join(work, "escape-dir/new.txt") }, symCtx).decision, "deny");

    // Dangling symlink escaping writeRoot
    assert.equal(evaluate("Write", { file_path: "dangling-escape" }, symCtx).decision, "deny");

    // Symlink to denied path blocked by pathDenied / Read
    assert.ok(pathDenied("secret-link", work, [secrets]));
    assert.ok(pathDenied("secret-dir-link/new-secret.txt", work, [secrets]));
    assert.equal(evaluate("Read", { file_path: "secret-link" }, symCtx).decision, "deny");
    assert.equal(evaluate("Read", { file_path: "secret-dir-link/token.txt" }, symCtx).decision, "deny");
    assert.equal(evaluate("Read", { file_path: "secret-dir-link/future.txt" }, symCtx).decision, "deny");

    // Safe symlink and new nested file inside writeRoot remain allowed
    assert.equal(evaluate("Write", { file_path: "safe-link" }, symCtx).decision, "allow");
    assert.equal(evaluate("Read", { file_path: "safe-link" }, symCtx).decision, "allow");
    assert.equal(evaluate("Write", { file_path: "new-sub/nested/file.txt" }, symCtx).decision, "allow");
  } finally {
    fs.rmSync(base, { recursive: true, force: true });
  }
});

test("cleanupSandboxPlaceholders removes newly-created 0-byte placeholders only", async () => {
  const { SANDBOX_PLACEHOLDERS, snapshotSandboxPlaceholders, cleanupSandboxPlaceholders } = await import("../src/index.mjs");
  assert.ok(SANDBOX_PLACEHOLDERS.has("package.json"));
  assert.ok(SANDBOX_PLACEHOLDERS.has(".env"));
  const base = fs.mkdtempSync(path.join(os.tmpdir(), "devtwin-placeholder-test-"));
  try {
    // Pre-existing 0-byte file and pre-existing non-empty file must never be removed.
    fs.writeFileSync(path.join(base, ".npmrc"), "");
    fs.writeFileSync(path.join(base, ".env.local"), "EXISTING=1\n");
    const existing = snapshotSandboxPlaceholders(base);

    // Simulate bwrap creating 0-byte placeholders and the agent creating a real non-empty placeholder + normal file.
    fs.writeFileSync(path.join(base, "package.json"), "");
    fs.writeFileSync(path.join(base, ".env"), "");
    fs.writeFileSync(path.join(base, "bunfig.toml"), "[install]\n");
    fs.writeFileSync(path.join(base, "empty-normal.txt"), "");

    const removed = cleanupSandboxPlaceholders(base, existing);
    assert.deepEqual(removed.sort(), [".env", "package.json"]);
    assert.equal(fs.existsSync(path.join(base, "package.json")), false);
    assert.equal(fs.existsSync(path.join(base, ".env")), false);
    assert.equal(fs.existsSync(path.join(base, ".npmrc")), true, "pre-existing 0-byte file must be kept");
    assert.equal(fs.existsSync(path.join(base, ".env.local")), true, "pre-existing non-empty file must be kept");
    assert.equal(fs.existsSync(path.join(base, "bunfig.toml")), true, "non-empty newly created file must be kept");
    assert.equal(fs.existsSync(path.join(base, "empty-normal.txt")), true, "non-placeholder 0-byte file must be kept");
  } finally {
    fs.rmSync(base, { recursive: true, force: true });
  }
});

test("root package.json stub replaces a missing or empty file and is removed afterwards", async () => {
  const { ROOT_PACKAGE_STUB, ensureRootPackageStub, removeRootPackageStub, snapshotSandboxPlaceholders,
          cleanupSandboxPlaceholders, scrubEnabled } = await import("../src/index.mjs");
  assert.deepEqual(Object.keys(JSON.parse(ROOT_PACKAGE_STUB)).sort(), ["description", "private"]);
  const base = fs.mkdtempSync(path.join(os.tmpdir(), "devtwin-stub-test-"));
  const pkg = path.join(base, "package.json");
  try {
    // Missing: written as valid JSON, survives placeholder cleanup, removed by removeRootPackageStub.
    assert.equal(ensureRootPackageStub(base), true);
    assert.equal(fs.readFileSync(pkg, "utf8"), ROOT_PACKAGE_STUB);
    const existing = snapshotSandboxPlaceholders(base);
    assert.deepEqual(cleanupSandboxPlaceholders(base, existing), []);
    assert.equal(removeRootPackageStub(base), true);
    assert.equal(fs.existsSync(pkg), false);

    // A leftover 0-byte placeholder is replaced too.
    fs.writeFileSync(pkg, "");
    assert.equal(ensureRootPackageStub(base), true);
    assert.equal(fs.readFileSync(pkg, "utf8"), ROOT_PACKAGE_STUB);
    removeRootPackageStub(base);

    // A real package.json is never touched.
    fs.writeFileSync(pkg, '{"name":"real"}\n');
    assert.equal(ensureRootPackageStub(base), false);
    assert.equal(removeRootPackageStub(base), false);
    assert.equal(fs.readFileSync(pkg, "utf8"), '{"name":"real"}\n');
  } finally {
    fs.rmSync(base, { recursive: true, force: true });
  }
  // The stub is only needed when bwrap masks paths: scrubbed engineer runs.
  assert.equal(scrubEnabled({ mode: "engineer" }, { CLAUDE_CODE_OAUTH_TOKEN: "t" }), true);
  assert.equal(scrubEnabled({ mode: "engineer", builtinSandbox: false }, {}), false);
  assert.equal(scrubEnabled({ mode: "complete" }, { CLAUDE_CODE_OAUTH_TOKEN: "t" }), false);
});

test("buildOptions disables env scrub for proxy-isolated sandboxes and cleans placeholders on PostToolUse", async () => {
  const { buildOptions } = await import("../src/index.mjs");
  const base = fs.mkdtempSync(path.join(os.tmpdir(), "devtwin-posttool-test-"));
  const origToken = process.env.CLAUDE_CODE_OAUTH_TOKEN;
  delete process.env.CLAUDE_CODE_OAUTH_TOKEN;
  try {
    // Pre-existing 0-byte .npmrc should be preserved across PostToolUse.
    fs.writeFileSync(path.join(base, ".npmrc"), "");

    const proxyIsolated = buildOptions({ mode: "engineer", cwd: base, prompt: "x", builtinSandbox: false }, new AbortController());
    assert.equal(proxyIsolated.env.CLAUDE_CODE_SUBPROCESS_ENV_SCRUB, "0");

    const tokenIsolated = buildOptions(
      { mode: "engineer", cwd: base, prompt: "x", builtinSandbox: false, env: { CLAUDE_CODE_OAUTH_TOKEN: "tok" } },
      new AbortController(),
    );
    assert.equal(tokenIsolated.env.CLAUDE_CODE_SUBPROCESS_ENV_SCRUB, "1");

    // PostToolUse hook is registered for Bash and removes newly created 0-byte package.json.
    assert.equal(proxyIsolated.hooks.PostToolUse[0].matcher, "Bash");
    const postHook = proxyIsolated.hooks.PostToolUse[0].hooks[0];
    fs.writeFileSync(path.join(base, "package.json"), "");
    await postHook({ tool_name: "Bash", tool_input: { command: "ls" } });
    assert.equal(fs.existsSync(path.join(base, "package.json")), false);
    assert.equal(fs.existsSync(path.join(base, ".npmrc")), true);
  } finally {
    if (origToken !== undefined) process.env.CLAUDE_CODE_OAUTH_TOKEN = origToken;
    fs.rmSync(base, { recursive: true, force: true });
  }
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
