# Lease-change approval in Slack

Proposed lease changes are posted to Slack. When Jeanne approves one, Jeanne Machine
creates the GitHub issue for the devs. Code: `leases/slack_approval.py`,
`api/routes_lease_approval.py`. Slack app manifest: `docs/slack-app-manifest.yaml`.

## What Jeanne sees

One post per state batch in #legal-lease-updates: a short list of the changes, any
questions for her, and two buttons. The full issue draft is the first reply in the
post's thread.

- **Approve**: the ✅ Approve button, a ✅ reaction on the post, or a thread reply
  that is just "approved" (also "approve", "lgtm", "looks good", "ship it").
- **Change or answer**: anything else, in the post's thread or loose in the channel.
  Claude rewrites the draft with it and posts version 2 in the post's thread, with its
  own buttons. The old post is marked replaced, and approving it does nothing. A message
  that isn't about the draft leaves it as it was.
- **Questions first**: a proposal with open questions can't be approved. The bot lists
  what still needs an answer; "skip 2" leaves that one to the devs. A question closes
  only with an answer recorded against it, and the answers go in the issue.
- **Loose messages** never approve anything. If several proposals are open, the bot asks
  which one is meant. An approval that arrives while a message is still being read waits
  for it, and goes ahead only if the draft didn't change.
- Only users in `LEASE_APPROVER_IDS` count. Anyone else gets a private "only the lease
  approvers can approve this" note.

On approval the issue is created in `LEASE_ISSUE_REPO` (turbotenant/main) with the
`Leasing Team` label, added to board 22, and the link is posted in the thread. The
issue ends with "Approved by <name> in Slack (link) on <date>". It never gets
`pending-jeanne-review`, since she has already approved it. The questions she answered
are listed at the end of the issue.

While `LEASE_ISSUE_DRY_RUN` is true (the default) nothing is created; the thread says
what would have been. Test proposals always go to `LEASE_TEST_ISSUE_REPO`
(chiphanna-foco/jeanne-machine) with the `lease-approval-test` label and no board.

A click, a reaction and a reply together still make one issue: each step is an atomic
status change on `lease_proposal`. If GitHub fails, the thread says so and the
proposal stays open, so approving again retries.

## Nothing she posts is missed

On 2026-12-24 Jeanne answered five questions as a channel message and approved six
seconds later. The bot only read thread replies, so the answers were dropped silently.
Now (`leases/inbox.py`):

- Every message, edit, file and reaction from an approver in the lease channel, any of
  its threads, or a DM with the bot is saved in `lease_inbox` before anything else
  happens, then sent to `LEASE_ALERT_CHANNEL` (a DM to Chip). So are approvals, held
  approvals and failures. An alert that doesn't send is retried.
- A sweep every 5 minutes re-reads the channel, its threads (posts up to 90 days old,
  messages up to 14) and the DMs, in case a Slack event never arrived or a redeploy
  interrupted something.
- If the sweep stops working for 20 minutes, `/health` shows `lease_inbox.ok: false`
  and the hourly GitHub watchdog posts to #chip-ai.

`/admin/lease-inbox/test-alert` (Admin panel: **Test Jeanne Alert**) proves the DM to Chip
works. `/admin/lease-inbox` (Admin panel: **Jeanne's Lease Messages**) lists each message, what
was done with it and when Chip was told. It returns message text, so don't call it through
`admin.yml` (this repo's Actions logs are public); use `/api/lease-inbox` with
`X-Jeanne-Key`. `POST /api/lease-proposals/{id}/redraft-preview` with `{"reply": "..."}`
shows what a reply would do to a draft without posting. Not covered: other channels, and DMs
the bot isn't in.

## Making a proposal

`POST /api/lease-proposals` with header `X-Jeanne-Key`:

```json
{"state": "WA", "title": "Washington lease changes (Dec 2026)",
 "summary": "- *Late Rent*: 5-day grace period\n- *NEW Flood disclosure*: leases signed from 1/1/2027",
 "changes": [
   {"clause": "Late Rent", "law": "RCW 59.18.170(2)", "in_force": "2019-07-28",
    "applies_by": "now"},
   {"clause": "Flood Disclosure (new)", "law": "RCW 59.18.060(13), SSB 6237",
    "in_force": "2026-06-11", "applies_by": "signing_date", "applies_from": "2027-01-01"}
 ],
 "questions": ["Keep tenants' 30-day notice, or move to the 20 days the law allows?"],
 "issue_body": "<the full issue, in the devs' format>",
 "test": false}
```

One proposal per state, with every change for that state (Jeanne's rule). Questions
go in the same proposal, not separate posts.

### Applies by (required for every change)

The devs build a different check depending on which leases a law covers (Djordje,
#leasing-team, 2026-12-21), so every change must say one of:

| `applies_by` | Means | Typical law wording |
|---|---|---|
| `signing_date` | Leases signed on or after `applies_from` | "leases entered into after …", "executed or renewed after …" |
| `lease_start_date` | Leases that start on or after `applies_from` | "tenancies commencing on or after …" |
| `now` | Every lease from the date it's in law, existing ones included | no clause limiting it to new leases |

`changes` is rendered as a "Which leases each change applies to" table at the top of
the issue. Without `changes`, the issue body must have an "Applies by" line per change,
or the proposal is refused (422). A signing-date law isn't covered by a lease start
date check: a lease signed after the date can start before it (renewals, late-signed
leases). The law scanner also records this per bill (`applies_by` on each item, with
`not_stated` when the text doesn't settle it); a person must settle `not_stated` before
a proposal goes out.

## Settings (Railway, service heartfelt-fulfillment)

| Variable | Secret | Value |
|---|---|---|
| `SLACK_BOT_TOKEN` | yes | Bot User OAuth Token (`xoxb-…`) from the Slack app |
| `SLACK_SIGNING_SECRET` | yes | Signing Secret from the Slack app's Basic Information |
| `LEASE_GITHUB_APP_ID` | no | GitHub App ID (preferred for real issues, see below) |
| `LEASE_GITHUB_APP_INSTALLATION_ID` | no | The app's installation ID on `turbotenant/main` |
| `LEASE_GITHUB_APP_PRIVATE_KEY` | yes | The whole `.pem` text. Literal `\n` instead of line breaks also works |
| `LEASE_GITHUB_TOKEN` | yes | Fine-grained token. Fallback for real issues when the app isn't set; used for test issues when it is. Not needed for the dry-run test |
| `LEASE_APPROVER_IDS` | no | Slack user ids, comma-separated. Test: Chip `U0645F5KJCQ`. Live: Jeanne `U03CM71G34K` |
| `LEASE_TEST_CHANNEL` | no | Where test posts go. `U0645F5KJCQ` = a DM from the bot to Chip. Replying there needs App Home → Messages Tab on, with "Allow users to send messages" checked (the manifest sets both) |
| `LEASE_ALERT_CHANNEL` | no | Who hears about every approver message, approval and failure. Default Chip `U0645F5KJCQ` (a DM from the bot) |
| `LEASE_ISSUE_DRY_RUN` | no | `true` (default) until the live switch, then `false` |
| `LEASE_SLACK_CHANNEL` | no | Default `C0C7N48M0KE` (#legal-lease-updates) |

`/admin/lease-approval-check` (Admin panel: **Check Lease Approval Setup**) shows what's
set, what's missing and the latest proposals.

### Which GitHub credentials are used

| App set (all 3) | Token set | Real issues (`turbotenant/main`) | Test issues (`chiphanna-foco/jeanne-machine`) |
|---|---|---|---|
| yes | yes | App | Token |
| yes | no | App | App (fails unless the app is installed there too) |
| no | yes | Token | Token |
| no | no | none: approvals act like a dry run | none |

If only one or two app settings are set, the app is ignored and the check endpoint lists
what's missing under `github.app_missing`. With the app set, the check also signs in as
the app and lists the repos it can reach (`github.app.repos`, `issue_repo_reachable`).

### GitHub App

Created by a turbotenant org admin: Settings → Developer settings → GitHub Apps → New.
No webhook. Repository permissions **Issues: Read and write**, **Metadata: Read**;
organization permissions **Projects: Read and write**; nothing else. Install it on
**Only select repositories → main**, then generate a private key (.pem). The app ID and
installation ID aren't secret; the .pem is, and goes to Railway from Chip's Mac only.
The server signs a 9-minute JWT with the key, swaps it for a 1-hour installation token,
keeps that in memory and refreshes it 5 minutes before it expires (and once on a 401).
Issues show as authored by the app (`<app-name>[bot]`). Needs `PyJWT[crypto]`.

### GitHub token

github.com → Settings → Developer settings → Fine-grained tokens → Generate new token:
resource owner **turbotenant**, repository access **Only select repositories → main**,
repository permissions **Issues: Read and write**, organization permissions
**Projects: Read and write**. The org may need to approve the token. Issues it creates
show as authored by the token's owner.
