#!/usr/bin/env node
// Claude Agent SDK worker. Protocol: one JSON request on stdin; NDJSON events on stdout:
//   {"type":"session","session_id"}            as soon as the SDK reports it (persisted for resume)
//   {"type":"denied","tool","reason"}          every PreToolUse denial (audited upstream)
//   {"type":"tool","tool"}                     every allowed tool call (audit trail)
//   {"type":"result", ...}                     exactly once, last line
// Exit code 0 even for budget/turn exhaustion — the result subtype carries that information.

import { query } from "@anthropic-ai/claude-agent-sdk";
import { evaluate, DEFAULT_DENY_PATHS } from "./policy.mjs";

const emit = (obj) => process.stdout.write(JSON.stringify(obj) + "\n");

async function readStdin() {
  const chunks = [];
  for await (const c of process.stdin) chunks.push(c);
  return JSON.parse(Buffer.concat(chunks).toString("utf8"));
}

const ENGINEER_TOOLS = ["Read", "Grep", "Glob", "Edit", "Write", "Bash", "TodoWrite"];

export function buildOptions(req, abortController) {
  const denyPaths = [...DEFAULT_DENY_PATHS, ...(req.policy?.denyPaths || [])];
  const cwd = req.cwd || process.cwd();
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

  const engineer = req.mode === "engineer";
  const mcpServers = engineer ? req.mcpServers || {} : {};
  const opts = {
    abortController,
    cwd,
    model: req.model || undefined,
    maxTurns: req.maxTurns ?? (engineer ? 25 : 2),
    maxBudgetUsd: req.maxBudgetUsd ?? 2.0,
    resume: req.resume || undefined,
    // Procedural memory: ~/.claude (skills, CLAUDE.md) + the repo's CLAUDE.md.
    settingSources: engineer ? ["user", "project"] : [],
    // "dontAsk": anything not pre-approved below is denied; hooks deny the dangerous subset of
    // what *is* approved. Nothing can prompt — there is no human on this TTY.
    permissionMode: "dontAsk",
    tools: engineer ? [...ENGINEER_TOOLS] : [],
    allowedTools: engineer ? [...ENGINEER_TOOLS, ...Object.keys(mcpServers).map((s) => `mcp__${s}`)] : [],
    mcpServers,
    hooks: { PreToolUse: [{ hooks: [preToolUse] }] },
    systemPrompt: engineer
      ? { type: "preset", preset: "claude_code", append: req.system || "" }
      : req.system || "You are a precise assistant. Answer only with the requested JSON.",
    env: { ...process.env, ...(req.env || {}), CLAUDE_CODE_SUBPROCESS_ENV_SCRUB: "1" },
    stderr: (d) => process.stderr.write(d),
  };
  if (req.outputSchema) opts.outputFormat = { type: "json_schema", schema: req.outputSchema };
  return opts;
}

async function main() {
  const req = await readStdin();
  const abortController = new AbortController();
  const timer = setTimeout(() => abortController.abort(), req.timeoutMs ?? 300_000);
  let sessionId = req.resume || null;
  let final = null;
  try {
    for await (const msg of query({ prompt: req.prompt, options: buildOptions(req, abortController) })) {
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
