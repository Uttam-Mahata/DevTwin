# Cloud integrations

These adapters have offline test coverage. Validate them in a test workspace before
granting access to production repositories. Each channel receives messages and
sends replies. Each code host pushes an approved branch and opens a draft.

## Example profile

Merge this example into your existing `devtwins` list. Replace all sample IDs.
Run `uv sync` after updating so the entry points are installed. Mount credential
files on the orchestrator only. Keep the worker's model credentials separate.

```yaml
devtwins:
  - id: demo
    owner_email: owner@example.com
    command_channel: slack
    self_dm_target: D012345
    governance: {rollout_phase: 1}
    channels:
      - provider: slack
        settings:
          team_id: T012345
          owner_id: U012345
          bot_id: U098765
          chat_ids: [C012345]
          token_file: /var/secrets/slack-token
          webhook_secret_file: /var/secrets/slack-signing
      - provider: github
        settings:
          project: org/service
          repo: service
          bot_id: "12345"
          token_file: /var/secrets/github-token
          webhook_secret_file: /var/secrets/github-hook
    codehosts:
      - provider: github
        settings:
          token_file: /var/secrets/github-token
    repos:
      - name: service
        url: https://github.com/org/service.git
        codehost: github
        base_ref: origin/main
```

## Incoming events

Expose only the required HTTPS routes through your ingress. For example, configure
Slack to send events to `/hooks/demo/slack`. The pattern is
`/hooks/{devtwin_id}/{channel_instance_name}`. Preserve request bytes and headers.
Use a different webhook secret for each integration. Use a dedicated account for
posting replies and set `bot_id` to its user ID so its messages are ignored.

- **Slack** uses [signed Events API requests](https://docs.slack.dev/authentication/verifying-requests-from-slack/)
  and [chat.postMessage](https://docs.slack.dev/reference/methods/chat.postMessage/).
  Subscribe to `message.im` and `app_mention`. Give the bot access to the configured
  channels and permissions for these events and chat writes. Use the bot's user ID,
  the owner's user ID, and their private DM channel ID. In this DM, plain
  `approve <thread_id>`, `reject <thread_id>` and `remember <fact>` also work.
- **Teams** uses delegated Microsoft Graph [chat reads](https://learn.microsoft.com/en-us/graph/api/chat-list-messages?view=graph-rest-1.0)
  and [chat sends](https://learn.microsoft.com/en-us/graph/api/chat-post-messages?view=graph-rest-1.0).
  Set `provider: teams`, `token_file` (Graph bearer token), `bot_id` (dedicated
  delegated user's Entra object ID), `owner_id`, `chat_ids`, and `direct_chat_ids`.
  Include only verified one-to-one chats in `direct_chat_ids`. If used for commands,
  include the private owner chat there and set `self_dm_target` to that ID.
  The account needs Chat.Read and ChatMessage.Send. Polling starts at startup
  (`poll_seconds` defaults to 30). Refresh the token file externally. No channel
  posts, backfill across restarts, or app-only Graph tokens are supported.
- **GitHub Issues** uses [signed webhooks](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries)
  and [issue comments](https://docs.github.com/en/rest/issues/comments).
  Subscribe to Issues and Issue comments. Opens, reopens, assignments and new
  issue comments are handled. PR comments are ignored.
- **GitLab Issues** uses `provider: gitlab`, project path `group/subgroup/repo`,
  numeric user ID, personal access token and the [webhook secret token](https://docs.gitlab.com/user/project/integrations/webhooks/)
  in `webhook_secret_file`. Enable issue and comment events. Handles opens,
  reopens and new [issue notes](https://docs.gitlab.com/api/notes/). Use HTTPS
  and the X-Gitlab-Token option.
- **Jira Cloud** uses `provider: jira`, project key as `project`, a site subdomain
  as `site`, account ID as `bot_id`, and `email` plus an API token in `token_file`.
  Configure [signed webhooks](https://developer.atlassian.com/cloud/jira/platform/webhooks/)
  for issue creation and new comments. Restricted comments are ignored. Replies
  use [Jira comment API v3](https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issue-comments/).

Each issue channel listens to the configured project, including tickets not assigned
to you. Limit event scope upstream and use a private test project. Set `repo` to a
configured repository name when there are several. Issue integrations post replies
only. They do not transition issues or edit fields.

## Draft pull requests

Use credential-free HTTPS repository URLs and set the matching `codehost` on each
repository. Give each token access only to the intended repositories. The adapter
needs Git read/write access and permission to list and create pull or merge requests.

| Provider | Repository | Settings |
| --- | --- | --- |
| [GitHub](https://docs.github.com/en/rest/pulls/pulls) | `https://github.com/org/repo.git` | `token_file` with a GitHub token |
| [GitLab](https://docs.gitlab.com/api/merge_requests/) | `https://gitlab.com/group/repo.git` | `token_file` with a personal access token. Uses the [Draft prefix](https://docs.gitlab.com/user/project/merge_requests/drafts/) |
| [Bitbucket Cloud](https://developer.atlassian.com/cloud/bitbucket/rest/api-group-pullrequests/) | `https://bitbucket.org/workspace/repo.git` | `email` and `token_file` with a Bitbucket API token |

Before pushing, the orchestrator checks the latest target and same-repository
open DevTwin branches for conflicts. None of these adapters merges automatically.
