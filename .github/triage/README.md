# Issue and pull request triage

A DocsGPT agent on DocsGPT Cloud triages issues and pull requests on this
repository. It acts on GitHub as `arc53-machine` and reports each decision to a
maintainer on Telegram.

## How it works

```
GitHub event ──► triage.yml ──► relay.py ──► docsgpt-cli agents trigger ──► DocsGPT Triage
                 (filters,       collects facts,  posts each payload to        labels, assigns,
                  skips bots)    writes payloads  the agent webhook, --wait    comments, Telegram
Every 3 hours ─► triage.yml ──► relay.py (sweep) ─────────────────────────────────────┤
DocsGPT schedule (daily, 07:00 UTC) ──► {"kind": "stale_sweep"} ──────────────────────┘
```

- **`relay.py`** turns an event into facts the agent would otherwise have to
  dig for: the author's history here, similar issues and open PRs, who claimed
  an issue and when, CI state (including fork runs waiting for approval),
  unresolved CodeRabbit threads, new dependencies and settings, missing
  locales, whether a UI change has a screenshot, and the bot's last review of
  the PR. It writes one payload file per job with its idempotency key; it
  never sees the webhook secret. Standard library only; tests in
  `tests/scripts/test_triage_relay.py`.
- **The sweep.** Every three hours `triage.yml` runs the relay with no
  event: it sends a review for each open contributor PR whose current commit
  the bot has not reviewed, oldest first and at most six a run. It catches
  what the events miss: a first-time contributor's PR, whose CI waits for a
  maintainer's approval and so never finishes, and a review skipped while
  checks were still running. A commit already reviewed is reviewed again only
  once its CI has finished, so the sweep never comments on an idle PR and
  resets its stale clock. It sends a review once per commit and CI state,
  keeping the keys it sent in the run's `triage-sweep-sent` artifact, since a
  review that ended without a comment (`not_a_fit`, or nothing new to say)
  leaves no marker on the PR. A review whose agent run failed is tried again by the next sweeps, three
  times in all. A commit CodeRabbit has not started on waits up to an hour for it.
  PRs labeled `blocked`, `duplicate`, `invalid`, `wontfix` or `spam` are left
  alone.
- **`docsgpt-cli agents trigger`** (pinned in both workflows as `CLI_VERSION`,
  checksum-verified) posts each payload with its `Idempotency-Key`, so a
  redelivered event returns the earlier run instead of running the agent again,
  and waits for the run: a failed agent run fails the workflow. The agent's
  answer is not printed, since Actions logs are public.
- **`agent.yaml`** is the agent: its prompt (the triage rules), model, tools
  and sources. `.github/workflows/triage-agent.yml` applies it with
  `docsgpt-cli agents apply` on every push to `main` that changes it, and
  syncs `AGENTS.md`, `CONTRIBUTING.md` and `frontend/DESIGN.md` into the
  agent's contributor guides when they change. The product docs
  (`docs/content/`, its `.md` and `.mdx` pages, uploaded as a folder) are
  synced every Monday, or by running the workflow with "Re-upload the product
  docs" ticked. Both use `sources upload --sync`: the source keeps its id and
  is updated in place, the CLI uploads only the files the source doesn't
  already hold, and only added, edited or removed files are re-embedded, so a
  week without docs changes uploads and embeds nothing. Two runs cost more:
  the first folder sync re-embeds every page once (the zip it replaces stored
  them as `content/API/...`, the folder as `API/...`), and a server without
  manifest syncs gets every file uploaded, though it still re-embeds only the
  changed ones. An
  upload that fails or times out doesn't stop the agent from being applied;
  the source keeps what it had and the run is marked failed. A failed run is
  reported on Telegram.
- The **triage manual** is a wiki source on DocsGPT Cloud
  (`docsgpt-triage-manual`): maintainers, label meanings, product scope and
  `/corrections.md`. Edit it in the DocsGPT UI; no deploy needed.

| Event | Kind | What the agent does |
| --- | --- | --- |
| Issue opened or reopened | `issue_opened` | Scores usefulness, clarity and spam; labels; asks for missing details, links a duplicate, or redirects a vulnerability report to private reporting; closes spam at 0.95+ |
| Comment asking to work on an issue | `issue_claim` | Assigns the first person who asks; an author who answered "willing to submit a PR" in the issue form counts as the first. Reassigns when the current assignment is stale; declines when someone already has a PR, a merged PR already fixes it, or the claimant is over-committed (2 open assignments, counting claims they made elsewhere in the last 30 minutes, or 3 open PRs) |
| Issue author replies to `needs-info` | `issue_author_reply` | Removes `needs-info` when answered |
| PR opened or ready | `pr_opened` | Quick pass: `needs-screenshot`, `heavy-dependency`, competing PRs, spam |
| CodeRabbit's check passed, CI finished, or the sweep | `pr_review` | Verdict `ready`, `changes_needed`, `not_a_fit` or `spam`; a new review comment when the verdict or the open items change, checked against the last review's text; `waiting-on-author` / `maintainer-review`; Telegram only when a maintainer has to act and the verdict changed. A fork PR whose CI waits for approval is reviewed before CI runs and again once it finishes. Skipped when the only new commits merge the base branch in |
| PR author comments while it waits on them | `pr_author_reply` | Judges a disputed item or a "done" against the last review; drops `stale`. While checks run on a new commit it leaves the verdict to the review of that commit |
| Comment that @-mentions the bot | `issue_mention`, `pr_mention` | Replies on the issue or PR; a maintainer's mention is a request it carries out, like a chat |
| Daily schedule | `stale_sweep` | `stale` after 14 idle days waiting on the author, closes 30 days later, frees assignments idle for 30 days |

Maintainers' comments and PRs, and anything a bot opens or comments, are skipped, except a
maintainer's comment that @-mentions the bot. Issues
maintainers open are triaged too (labels, duplicates, the Telegram report) but get no comment.
Maintainers are the logins in the `TRIAGE_MAINTAINERS` variable (default: the list in
`relay.py`) plus anyone GitHub reports as owner, member or collaborator; org membership is
often private, so the list is what catches most of them.

You can also chat with the agent in DocsGPT ("is #2500 a valid issue?"). It answers in the
chat, sends nothing to Telegram, and changes GitHub only when you ask.

## Setup

1. **GitHub tool.** A DocsGPT MCP tool named `arc53-machine-triage` pointed at
   `https://api.githubcopilot.com/mcp/`, signed in as `arc53-machine` (repo role
   Triage; token permissions Issues and Pull requests read/write, Contents and
   Metadata read). Give it the static headers `Mcp-Param-owner: arc53` and
   `Mcp-Param-repo: DocsGPT`: GitHub's server requires them for repository
   tools, and they also pin the bot to this repository. Leave only these
   actions on: `get_me`, `issue_read`, `list_issues`, `list_pull_requests`,
   `pull_request_read`, `search_issues`, `search_pull_requests`,
   `get_file_contents`, `get_label`, `get_commit`, `list_commits`,
   `search_code`, and for live mode `issue_write`, `add_issue_comment`,
   `update_pull_request`, `update_issue_comment`.
2. **Telegram tool** named `PikaMail`, with the chat id fixed.
3. **Agent.** Run the *Triage agent* workflow (or `docsgpt-cli agents apply -f
   .github/triage/agent.yaml`), then publish the agent once in the UI. A draft
   agent has no API key, and without one DocsGPT runs it with the owner's
   chat tools instead of its own.
4. **Schedule.** On the agent's Schedules tab: daily, instruction
   `{"kind": "stale_sweep", "mode": "shadow"}`.
5. **Repository settings** (Settings → Secrets and variables → Actions):

   | Name | Kind | Value |
   | --- | --- | --- |
   | `TRIAGE_WEBHOOK_URL` | secret | The agent's webhook URL (agent → More actions → Access Details) |
   | `DOCSGPT_TRIAGE_PAT` | secret | A DocsGPT personal access token with `agents:read`, `agents:write`, `prompts:read`, `prompts:write`, `sources:read`, `sources:write`, `tools:read`, `models:read`. Its owner needs the Editor role in the agent's team. Deploys fail once it expires |
   | `DOCSGPT_TRIAGE_WORKSPACE` | variable | The id of the team that owns the agent and its sources; unset means the token owner's Personal workspace. Update it when the agent moves, or deploys no longer find the agent |
   | `TRIAGE_ALERT_TELEGRAM_TOKEN`, `TRIAGE_ALERT_TELEGRAM_CHAT_ID` | secrets | Optional: the Telegram bot token and chat id that a failed *Triage agent* run reports to |
   | `TRIAGE_MODE` | variable | `shadow` to start; both workflows stay off while it is unset |
   | `TRIAGE_BOT_LOGIN` | variable | Optional, defaults to `arc53-machine` |
   | `TRIAGE_MAINTAINERS` | variable | Optional, comma-separated logins; defaults to the list in `relay.py` |
6. **Actions policies.** GitHub blocks `pull_request_target` on public
   repositories by default. An admin allows it in Settings → Actions →
   Policies, with one active policy per workflow file that restricts events to:

   | Workflow file | Allowed events |
   | --- | --- |
   | `.github/workflows/triage.yml` | `pull_request_target`, `issues`, `issue_comment`, `check_run`, `workflow_run`, `schedule`, `workflow_dispatch` |
   | `.github/workflows/labeler.yml` | `pull_request_target` |

   Allow every event in the row, not only `pull_request_target`: the policy is
   an allowlist, so an event it leaves out no longer starts the workflow. Target
   the two files only, so the default block still covers the other workflows.
   Without the policies, `pull_request_target` runs fail at startup: `pr_opened`
   never runs and the labeler labels nothing. The other events still work, so
   CodeRabbit's check and the sweep still review PRs.

## Modes

- **`shadow`**: the agent writes nothing to GitHub. Each Telegram report lists
  what it would have done and the comment it would have posted.
- **`live`**: set `TRIAGE_MODE=live`, switch on the four write actions of the
  GitHub tool, and change the schedule's instruction to `"mode": "live"`.

## Running it by hand

- Actions → *Triage* → *Run workflow* with an issue or PR number. A manual run
  always reports to Telegram.
- Locally, to see the facts without sending anything:
  `GITHUB_TOKEN=$(gh auth token) python .github/triage/relay.py --pr 2838`.
  `--sweep` instead of `--pr` lists what a sweep would review and prints those
  payloads. It doesn't know what the scheduled sweeps already sent, so it can
  include PRs they skip.
- To send one by hand (`--out` writes `jobs.tsv` and the payload files):

  ```bash
  GITHUB_TOKEN=$(gh auth token) python .github/triage/relay.py --pr 2838 --out /tmp/triage
  cut -f2 /tmp/triage/jobs.tsv | xargs -I{} docsgpt-cli agents trigger -f {} --webhook-url "$URL" --wait
  ```

## Correcting it

When the bot gets something wrong, add an entry to `/corrections.md` in the
`docsgpt-triage-manual` wiki (date, item, what it did, what it should have
done, the rule from now on). Rules that should always hold belong in the
prompt in `agent.yaml`.
