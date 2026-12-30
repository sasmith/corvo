# Deploying Corvo

Merging to `main` checks and builds Corvo on GitHub, then waits for Alex's approval. An
approved deploy replaces the code of the six functions and nothing else. The spending limits
live in AWS and at each provider, outside anything a deploy can change.

| Step | Where | Credentials |
|---|---|---|
| Lint, tests, build the image, smoke-test it | `ci.yml`, on pull requests and on `main` | none |
| Show what changed since the last deploy | `deploy.yml`, on the run's page | read-only GitHub |
| **Alex approves** | the `production` environment, on the web or a phone | |
| Push the image, update the functions, check heycorvo.com, undo if that fails | `infra/release.py` | an AWS role that can only do this |

To approve: open the notification (or **Actions → Deploy**), read the summary, then
**Review deployments → production → Approve and deploy**. Only the newest commit on `main`
can be deployed; an older run fails if approved.

**Changes to `infra/stack.py` or `infra/app.py` are not deployed this way.** The summary says so when
there are some. Run `infra/deploy.sh corvo` from an up-to-date `main` as before.

**To go back:** Actions → **Rollback** → Run workflow, with the full commit id of an earlier
deploy from GitHub, then approve it. Revert the bad commit on `main` too, or the next deploy
brings it back (and its summary won't mention it).

## The limits

`infra/guard/settings.json` holds the numbers; `infra/guard.py limits` applies them.

- **Functions running at once:** Web 10, Worker 2, the other four 1 each. All of them flat out
  cost about $24 a day.
- **The breaker** (`infra/guard/breaker.py`) looks every 5 minutes at the last hour and day of
  Polly characters, function time, logs and mail. Over a limit it sets every function to zero
  and denies every action to the stack's roles.
- **The AWS budget** trips the same breaker at 100%.
- **Polly** works in `us-east-1` only (the permissions boundary).
- **The organization policy** denies the account every service and region Corvo doesn't use.

It watches use, not the bill, so it reacts in minutes; the budget works from billing data that can
be a day old. DynamoDB and S3 requests have only the budget and the concurrency limits.

The breaker can't see spending with a stolen Anthropic, ElevenLabs or Azure key. Those need the
providers' own limits (docs/ACCOUNTS.md, "Provider-side limits"). Azure's paid tier has no
hard stop. No limit protects learners' data either: only the approval does.

### When the breaker trips

You get an email with the reason, and heycorvo.com is down. Podcast feeds still work.

1. Find the cause. If a deploy did it, plan to roll back as soon as the functions run again.
2. `uv run python infra/guard.py reset corvo`. Use before the reset no longer counts.
3. If it says the AWS budget's own stop is still on, see docs/AWS-ACCOUNT.md, "When the
   budget stops Corvo".

To stop Corvo by hand: `uv run python infra/guard.py trip corvo`.

## Setting it up (Alex, once)

From an up-to-date `main` on the Mac, signed in with `aws sso login --profile corvo-admin`.
Deploys stay off until step 7.

```sh
uv sync --group infra
infra/iam/setup.sh corvo                                  # 1. Polly's region
infra/deploy.sh corvo                                     # 2. settings the new images need
infra/budget.sh corvo 25                                  # 3. the budget, if it isn't there
uv run python infra/guard.py limits corvo                 # 4. limits and breaker
uv run python infra/guard.py trip corvo                   # 5. drill: the site goes down,
uv run python infra/guard.py reset corvo                  #    and comes back
uv run python infra/guard.py pipeline corvo               # 6. GitHub's role in AWS
uv run python infra/guard.py github corvo                 # 7. protection, then deploys on
uv run python infra/guard.py org-policy corvo --management-profile old-admin   # 8.
```

- After step 4, confirm the subscription email, or you won't hear from the breaker. If it says
  the account may run too few functions at once, ask for more in Service Quotas and repeat it.
- Step 7 uses your `gh` login. From then on `main` takes changes only through pull requests with
  passing checks, so Hermes can't push to it directly. It ends with one box to untick by hand.
- **Tokens:** anything holding a GitHub token of yours with full `repo` access can approve a deploy
  through GitHub's API. Give Hermes a fine-grained token for this repo without the Deployments
  permission.
- **Providers:** set the limits in docs/ACCOUNTS.md, "Provider-side limits".

`infra/guard.py status corvo` shows what is in place.

The AWS role trusts only this repository's `production` environment, by GitHub's permanent ids
(`SUBJECT` in `infra/guard.py`). Moving the repository means updating them and running
`pipeline` again.
