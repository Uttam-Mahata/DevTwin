#!/usr/bin/env node
// Claude Agent SDK worker. Protocol: one JSON request on stdin; NDJSON events on stdout:
//   {"type":"session","session_id"}            as soon as the SDK reports it (persisted for resume)
//   {"type":"denied","tool","reason"}          every PreToolUse denial (audited upstream)
//   {"type":"tool","tool"}                     every allowed tool call (audit trail)
//   {"type":"result", ...}                     exactly once, last line
// Exit code 0 even for budget/turn exhaustion — the result subtype carries that information.

import { existsSync, lstatSync, readFileSync, unlinkSync } from "node:fs";
import path from "node:path";
import { evaluate, DEFAULT_DENY_PATHS } from "./policy.mjs";

// Names Claude Code's bubblewrap sandbox creates as 0-byte mount-point placeholders in cwd
// when they do not already exist (must match SANDBOX_PLACEHOLDERS in src/devtwin/execution/worktree.py).
export const SANDBOX_PLACEHOLDERS = new Set([
  ".env",
  ".env.local",
  ".env.development",
  ".env.development.local",
  ".env.production",
  ".env.production.local",
  ".env.test",
  ".env.test.local",
  ".gitmodules",
  ".npmrc",
  ".yarnrc",
  ".yarnrc.yml",
  "bunfig.toml",
  "package.json",
  "package-lock.json",
  "pnpm-lock.yaml",
  "yarn.lock",
]);

export function snapshotSandboxPlaceholders(cwd) {
  const existing = new Set();
  if (!cwd) return existing;
  for (const name of SANDBOX_PLACEHOLDERS) {
    if (existsSync(path.join(cwd, name))) existing.add(name);
  }
  return existing;
}

export function cleanupSandboxPlaceholders(cwd, existingPlaceholders = new Set()) {
  const removed = [];
  if (!cwd) return removed;
  for (const name of SANDBOX_PLACEHOLDERS) {
    if (existingPlaceholders.has(name)) continue;
    const full = path.join(cwd, name);
    try {
      const st = lstatSync(full);
      if (st.isFile() && st.size === 0) {
        unlinkSync(full);
        removed.push(name);
      }
    } catch {
      // File does not exist or cannot be removed; ignore.
    }
  }
  return removed;
}

const emit = (obj) => process.stdout.write(JSON.stringify(obj) + "\n");

async function readRequest() {
  // gVisor sandbox pods get the request as a mounted file; the subprocess backend pipes it on stdin.
  if (process.env.DEVTWIN_REQUEST_FILE) {
    const { readFile } = await import("node:fs/promises");
    return JSON.parse(await readFile(process.env.DEVTWIN_REQUEST_FILE, "utf8"));
  }
  const chunks = [];
  for await (const c of process.stdin) chunks.push(c);
  return JSON.parse(Buffer.concat(chunks).toString("utf8"));
}

const ENGINEER_TOOLS = ["Read", "Grep", "Glob", "Edit", "Write", "Bash", "TodoWrite"];

export function buildOptions(req, abortController, { existingPlaceholders } = {}) {
  const denyPaths = [...DEFAULT_DENY_PATHS, ...(req.policy?.denyPaths || [])];
  const cwd = req.cwd || process.cwd();
  const existing = existingPlaceholders ?? snapshotSandboxPlaceholders(cwd);
  const preToolUse = async (input) => {
    const verdict = evaluate(input.tool_name, input.tool_input, { cwd, denyPaths, writeRoot: req.cwd });
    if (verdict.decision === "deny") {
      emit({ type: "denied", tool: input.tool_name, reason: verdict.reason });
      return {
        hookSpecificOutput: {
          hookEventName: "PreToolUse",
          permissionDecision: "deny",
          permissionDecisionReason: verdict.reason,
        },
      };
    }
    emit({ type: "tool", tool: input.tool_name });
    return {};
  };
  const postToolUse = async (input) => {
    if (input?.tool_name === "Bash") cleanupSandboxPlaceholders(cwd, existing);
    return {};
  };

  const engineer = req.mode === "engineer";
  const mcpServers = engineer ? req.mcpServers || {} : {};
  const mergedEnv = { ...process.env, ...(req.env || {}) };
  const hasOAuthToken = Boolean(mergedEnv.CLAUDE_CODE_OAUTH_TOKEN);
  // Scrubbing keeps the OAuth token out of tool subprocesses and needs bubblewrap. Turn it off for
  // tool-less calls (triage, summaries) and for outer-sandboxed pods with no OAuth token in env
  // (e.g., gVisor / agent-sandbox pods using an L7 egress proxy) so bwrap is not invoked unnecessarily.
  const scrubEnv = engineer && !(req.builtinSandbox === false && !hasOAuthToken);
  const opts = {
    abortController,
    cwd,
    model: req.model || undefined,
    maxTurns: req.maxTurns ?? (engineer ? 25 : 2),
    maxBudgetUsd: req.maxBudgetUsd ?? 2.0,
    resume: req.resume || undefined,
    // Never load "project" settings from untrusted target repos (.claude/settings.json, CLAUDE.md).
    // Isolated sandboxes use [] so only explicit worker options apply; local engineer runs keep ["user"].
    settingSources: engineer ? (req.builtinSandbox === false ? [] : ["user"]) : [],
    // "dontAsk": anything not pre-approved below is denied; hooks deny the dangerous subset of
    // what *is* approved. Nothing can prompt — there is no human on this TTY.
    permissionMode: "dontAsk",
    tools: engineer ? [...ENGINEER_TOOLS] : [],
    allowedTools: engineer ? [...ENGINEER_TOOLS, ...Object.keys(mcpServers).map((s) => `mcp__${s}`)] : [],
    mcpServers,
    hooks: {
      PreToolUse: [{ hooks: [preToolUse] }],
      PostToolUse: [{ matcher: "Bash", hooks: [postToolUse] }],
    },
    systemPrompt: engineer
      ? {
          type: "preset",
          preset: "claude_code",
          append: [readFileSync(new URL("../../AGENTS.md", import.meta.url), "utf8"), req.system]
            .filter(Boolean).join("\n\n"),
        }
      : req.system || "You are a precise assistant. Answer only with the requested JSON.",
    env: { ...mergedEnv, CLAUDE_CODE_SUBPROCESS_ENV_SCRUB: scrubEnv ? "1" : "0" },
    stderr: (d) => process.stderr.write(d),
  };
  // When an outer sandbox (gVisor) isolates the worker, Claude Code's own bubblewrap sandbox is redundant
  // and cannot start without user namespaces; turn it off explicitly so Bash works.
  if (req.builtinSandbox === false) opts.sandbox = { enabled: false };
  if (req.outputSchema) opts.outputFormat = { type: "json_schema", schema: req.outputSchema };
  return opts;
}

// Fail-closed egress gate for sandbox pods. NetworkPolicy rules are programmed a few seconds *after* a pod
// starts, so wait until every internal target in DEVTWIN_EGRESS_DENY_PROBES ("host:port,...") is unreachable
// before the agent runs; if any is still reachable after the deadline, refuse to start.
export async function egressGate(probes, { deadlineMs = 60_000, connectTimeoutMs = 1500 } = {}) {
  const net = await import("node:net");
  const reachable = (host, port) => new Promise((resolve) => {
    const sock = net.connect({ host, port: Number(port) });
    const done = (ok) => { sock.destroy(); resolve(ok); };
    sock.setTimeout(connectTimeoutMs, () => done(false));
    sock.once("connect", () => done(true));
    sock.once("error", () => done(false));
  });
  const targets = probes.split(",").map((p) => p.trim()).filter(Boolean).map((p) => p.split(":"));
  const start = Date.now();
  while (Date.now() - start < deadlineMs) {
    const open = [];
    for (const [h, port] of targets) if (await reachable(h, port)) open.push(`${h}:${port}`);
    if (open.length === 0) return { ok: true, waitedMs: Date.now() - start };
    await new Promise((r) => setTimeout(r, 1000));
  }
  return { ok: false, waitedMs: Date.now() - start };
}

async function main() {
  const { query } = await import("@anthropic-ai/claude-agent-sdk");
  const req = await readRequest();
  if (process.env.DEVTWIN_EGRESS_DENY_PROBES) {
    const gate = await egressGate(process.env.DEVTWIN_EGRESS_DENY_PROBES);
    emit({ type: "gate", ok: gate.ok, waited_ms: gate.waitedMs });
    if (!gate.ok) {
      emit({ type: "result", subtype: "error_sandbox_network", is_error: true,
             result: "sandbox egress policy not enforced (internal targets reachable); refusing to run" });
      return;
    }
  }
  const abortController = new AbortController();
  const timer = setTimeout(() => abortController.abort(), req.timeoutMs ?? 300_000);
  const cwd = req.cwd || process.cwd();
  const existingPlaceholders = snapshotSandboxPlaceholders(cwd);
  let sessionId = req.resume || null;
  let final = null;
  try {
    const options = buildOptions(req, abortController, { existingPlaceholders });
    for await (const msg of query({ prompt: req.prompt, options })) {
      if (msg.session_id && msg.session_id !== sessionId) {
        sessionId = msg.session_id;
        emit({ type: "session", session_id: sessionId });
      }
      if (msg.type === "result") final = msg;
    }
  } catch (err) {
    final = { subtype: abortController.signal.aborted ? "error_timeout" : "error_during_execution",
              is_error: true, result: String(err?.message || err) };
  } finally {
    clearTimeout(timer);
    cleanupSandboxPlaceholders(cwd, existingPlaceholders);
  }
  emit({
    type: "result",
    subtype: final?.subtype ?? "error_no_result",
    is_error: Boolean(final?.is_error) || (final?.subtype ?? "").startsWith("error"),
    session_id: sessionId,
    result: final?.result ?? "",
    structured_output: final?.structured_output ?? null,
    total_cost_usd: final?.total_cost_usd ?? 0,
    num_turns: final?.num_turns ?? 0,
    permission_denials: (final?.permission_denials || []).map((d) => d.tool_name),
  });
}

if (import.meta.url === `file://${process.argv[1]}`) {
  main().catch((e) => {
    emit({ type: "result", subtype: "error_fatal", is_error: true, result: String(e?.stack || e) });
    process.exitCode = 1;
  });
}
