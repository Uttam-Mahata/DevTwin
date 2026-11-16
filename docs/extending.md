# Extending the twin

## Add a provider (Slack, Teams, GitHub, Jira, GitLab, ...)

1. Implement the protocol from `twin/providers/base.py`:

   ```python
   from twin.providers.base import ChannelProvider
   from twin.domain import InboundEvent, OutboundMessage, ConversationKind, thread_key

   class SlackChannel(ChannelProvider):
       name = "slack"

       async def events(self):                 # long-running stream (Socket Mode, RTM...)
           async for raw in self._socket():
               yield InboundEvent(
                   event_id=raw["event_id"], twin_id=self.twin.id, provider=self.ctx.instance,
                   thread_id=thread_key(self.twin.id, "slack", raw["channel"], raw.get("thread_ts", raw["ts"])),
                   conversation=ConversationKind.DIRECT if raw["channel_type"] == "im" else ConversationKind.GROUP,
                   target=raw["channel"], reply_ref=raw.get("thread_ts", raw["ts"]),
                   sender_id=self._email(raw["user"]), text=raw["text"],
                   mentions_owner=f"<@{self.settings['owner_user_id']}>" in raw["text"])

       def parse_webhook(self, headers, body):  # or push-based instead of events()
           ...

       async def send(self, msg: OutboundMessage):   # post as the owner (user token)
           ...
   ```

   A code host implements `CodeHostProvider.create_draft_pr`, `apply_action`, and optionally
   `mcp_servers()` (read-only MCP tools for the worker) and `git_auth_env()`.

2. Register it, either in your own package's `pyproject.toml`:

   ```toml
   [project.entry-points."twin.channels"]
   slack = "twin_slack:SlackChannel"
   ```

   or in code with `twin.registry.register("channels", "slack", SlackChannel)`.

3. Reference it in `twins.yaml`: `channels: [{provider: slack, settings: {...}}]`.

The graph, governance, memory and HITL stay the same. Providers only translate to and from the
domain types. `sender_id` must equal `owner_email` for the owner's own messages, so the self-loop
filter works.

LLMs (`twin.llms`), embedders (`twin.embedders`) and sanitizers (`twin.sanitizers`) plug in the same
way. `LLM.structured(task, ...)` receives a stable task label, so you can route triage to a small
model per task.

## Add another person's twin

Add a block under `twins:` with that person's `owner_email`, credentials (`claude_token_file`, gws
`credentials_file`/`config_dir`, AzDO `pat_file`), channels, repos and governance policy. Each twin
gets:

* its own provider instances, so credentials never cross twins
* its own worktree tree `/workspace/twins/<id>/…` and git branches
* thread ids prefixed `<id>.` (`/approve` across twins is refused)
* personal memory namespaces `("twin", <id>, …)`

## Teams

Put twins in a `team`. Team members share `("team", <team>, "semantic", scope)` facts (written with
`/remember --team …`). If `shared_episodic: true`, they also share distilled resolutions, so a fix
one twin learned can be recalled by the others.

## Scaling notes

The pod is a single writer because the per-thread mutex is in-process. To shard many twins,
run one StatefulSet per shard and give each a `twins.yaml` with a subset of twins. They can all share
one Postgres, since every key is twin-namespaced.
