// Deterministic PreToolUse policy. Pure functions (aside from symlink resolution) so they are
// unit-testable without the SDK.
//
// IMPORTANT: PreToolUse is a defense-in-depth guardrail, NOT the primary security boundary.
// Bash commands and arbitrary subprocesses can find ways around regex/path heuristics; the primary
// security boundary is the outer isolation stack (gVisor user-space kernel + L7 egress proxy +
// credential isolation where code-host and LLM secrets never enter the sandbox).
//
// The model never gets to push, merge, mutate work items, or read credentials: those are denied
// here regardless of what the prompt (or a prompt-injected chat message) says. Write actions are
// *proposed* in the structured result and executed by the orchestrator after HITL approval.

import fs from "node:fs";
import path from "node:path";
import os from "node:os";

const HOME = os.homedir();

export const DEFAULT_DENY_PATHS = [
  "/var/secrets",
  "/run/secrets",
  "/proc",
  "/etc/shadow",
  path.join(HOME, ".config/gws"),
  path.join(HOME, ".config/devtwin"),
  path.join(HOME, ".claude"),
  path.join(HOME, ".azure"),
  path.join(HOME, ".aws"),
  path.join(HOME, ".ssh"),
  path.join(HOME, ".git-credentials"),
];

// A `_`-delimited segment equal to a secret word: $GITHUB_TOKEN, ${API_KEY}, $PAT — but not $PATH.
const SECRET_VAR =
  /\$\{?([A-Za-z0-9]+_)*(TOKEN|SECRET|PASSWORD|PAT|KEY|CREDENTIALS?|AUTH|OAUTH)(_[A-Za-z0-9]+)*\}?(?![A-Za-z0-9_])/i;

// [regex, reason]
const BASH_DENY = [
  [/(^|[\s;&|`(])(env|printenv)(\s|$|;|\|)/, "environment inspection is not allowed"],
  [/(^|[\s;&|`(])(export\s+-p|declare\s+-x|set)(\s*$|\s*[;|&])/, "environment inspection is not allowed"],
  [/\/proc\//, "access to /proc is not allowed"],
  [SECRET_VAR, "reading credential variables is not allowed"],
  [/\bgit\b[^;&|]*\bpush\b/, "git push is performed by the orchestrator after approval"],
  [/\bgit\b[^;&|]*--force\b|\bgit\b[^;&|]*\s-f\b[^;&|]*\bpush/, "force operations are not allowed"],
  [/\bgit\b[^;&|]*\b(remote\s+(add|set-url)|config\s+[^;&|]*credential)/, "changing git remotes/credentials is not allowed"],
  [/\baz\s+(repos|boards|devops|pipelines)\b/, "Azure DevOps mutations go through approved actions"],
  [/\bgh\s+(pr|api|repo)\b/, "code-host CLIs are not available to the worker"],
  [/\bgws\b/, "Workspace CLI is not available to the worker"],
  [/169\.254\.169\.254|metadata\.google\.internal|fd00:ec2::254/, "cloud metadata endpoints are blocked"],
  [/\bkubectl\b|\/var\/run\/secrets/, "cluster access is not allowed"],
];

const MCP_WRITE = /(create|update|delete|merge|add|link|vote|complete|reply|set|run|queue|push|abandon|reactivate|assign|upload|edit|write|close|resolve)/i;

const MAX_SYMLINK_HOPS = 40;

function expandHome(p) {
  return p.replace(/^~(?=$|\/)/, HOME);
}

function matchesPrefix(candidate, prefix) {
  const norm = prefix.endsWith("/") && prefix.length > 1 ? prefix.slice(0, -1) : prefix;
  return candidate === norm || candidate.startsWith(norm + "/");
}

// Resolve symlinks via fs.realpathSync, walking up to the nearest existing parent when the target
// does not yet exist and following dangling symlinks so Write/Edit cannot escape writeRoot.
function resolveRealPath(absPath) {
  let cur = path.resolve(absPath);
  const tail = [];
  let hops = 0;
  while (true) {
    try {
      const real = fs.realpathSync(cur);
      return { path: tail.length ? path.join(real, ...tail.reverse()) : real, loop: false };
    } catch (err) {
      if (err && err.code === "ELOOP") {
        return { path: tail.length ? path.join(cur, ...tail.reverse()) : cur, loop: true };
      }
      if (err && err.code !== "ENOENT" && err.code !== "ENOTDIR") {
        return { path: tail.length ? path.join(cur, ...tail.reverse()) : cur, loop: false };
      }
      try {
        const st = fs.lstatSync(cur);
        if (st.isSymbolicLink()) {
          if (++hops > MAX_SYMLINK_HOPS) {
            return { path: tail.length ? path.join(cur, ...tail.reverse()) : cur, loop: true };
          }
          const target = fs.readlinkSync(cur);
          cur = path.resolve(path.dirname(cur), target);
          continue;
        }
      } catch {
        // cur does not exist; walk up to its parent directory.
      }
      const parent = path.dirname(cur);
      if (parent === cur) {
        return { path: tail.length ? path.join(cur, ...tail.reverse()) : cur, loop: false };
      }
      tail.push(path.basename(cur));
      cur = parent;
    }
  }
}

export function pathDenied(p, cwd, denyPaths = DEFAULT_DENY_PATHS) {
  if (!p || typeof p !== "string") return null;
  const abs = path.resolve(cwd || "/", expandHome(p));
  const resolved = resolveRealPath(abs);
  if (resolved.loop) return "symlink loop is blocked";
  for (const d of denyPaths) {
    const realD = resolveRealPath(d).path;
    if (
      matchesPrefix(abs, d) ||
      matchesPrefix(resolved.path, d) ||
      matchesPrefix(resolved.path, realD)
    ) {
      return `access to ${d} is blocked`;
    }
  }
  return null;
}

function bashMentionsDeniedPath(cmd, denyPaths) {
  const expanded = cmd.replace(/(^|[\s"'=])~(?=\/)/g, `$1${HOME}`).replace(/\$HOME|\$\{HOME\}/g, HOME);
  for (const d of denyPaths) if (expanded.includes(d)) return `access to ${d} is blocked`;
  return null;
}

/**
 * @returns {{decision: "allow"|"deny", reason?: string}}
 */
export function evaluate(toolName, input, { cwd, denyPaths = DEFAULT_DENY_PATHS, writeRoot } = {}) {
  input = input || {};
  if (toolName === "Bash") {
    const cmd = String(input.command || "");
    for (const [re, reason] of BASH_DENY) if (re.test(cmd)) return { decision: "deny", reason };
    const p = bashMentionsDeniedPath(cmd, denyPaths);
    if (p) return { decision: "deny", reason: p };
    return { decision: "allow" };
  }
  if (["Read", "Grep", "Glob", "Edit", "Write", "NotebookEdit", "MultiEdit"].includes(toolName)) {
    const target = input.file_path || input.path || input.notebook_path || (toolName === "Glob" ? input.path : null);
    const denied = pathDenied(target, cwd, denyPaths);
    if (denied) return { decision: "deny", reason: denied };
    if (["Edit", "Write", "NotebookEdit", "MultiEdit"].includes(toolName) && writeRoot && target) {
      const abs = path.resolve(cwd || "/", expandHome(target));
      const resolvedTarget = resolveRealPath(abs);
      if (resolvedTarget.loop) return { decision: "deny", reason: "symlink loop is blocked" };
      const resolvedRoot = resolveRealPath(writeRoot);
      if (!matchesPrefix(resolvedTarget.path, resolvedRoot.path))
        return { decision: "deny", reason: `writes are confined to ${writeRoot}` };
    }
    return { decision: "allow" };
  }
  if (toolName.startsWith("mcp__")) {
    const op = toolName.split("__").slice(2).join("__");
    if (MCP_WRITE.test(op)) return { decision: "deny", reason: "MCP write operations must be proposed, not executed" };
    return { decision: "allow" };
  }
  return { decision: "allow" };
}
