# Accounts, sign-in and spending caps

Corvo is **invite-only**. People get an account from an invite link, and sign in with an
email that holds both a **link** and a **6-digit code**. Each month, spending is capped
per account and overall.

| piece | where |
|---|---|
| accounts, invites, sign-in tokens, sessions, rate limits, suppressed addresses | DynamoDB table `AccountsTable` (stack output), `src/corvo/accounts.py` |
| the sign-in flow, mail, Turnstile, cookies | `src/corvo/signin.py`; routes in `aws_lambda.api` |
| bounces and complaints | SES configuration set `Corvo-Mail` → SNS `MailEvents` → `MailEventsHandler` Lambda |
| spending caps | `src/corvo/spend.py`; `[spend]` in `infra/corvo.cloud.toml` |
| operator commands | `corvo invite …`, `corvo accounts …`, `corvo spend` (`src/corvo/cli_accounts.py`) |

## Signing in

1. The page (`/`, `/c/<course>` or `/join/<invite>`) asks for an email, with a Cloudflare
   Turnstile check. It sends `POST /auth/start {email, invite?, turnstile, next}`.
2. If the address may sign in (it has an account, or the invite is good for it), SES sends
   **one email** from `login@heycorvo.com`. The subject holds the code, and the body holds a
   **Sign in** link (`/auth/link?t=…`) and the code. Both work **once**, for **15 minutes**.
   A newer email's code replaces the older one.
3. **The link** signs in whichever browser opens it. The page at `/auth/link` posts the
   token back with `POST /auth/link`. Doing it this way means a mail scanner that fetches
   the link doesn't use it up. The browser gets the session cookie.
4. **The code** is for the app on the home screen, whose storage is separate from Safari's:
   type it in, and `POST /auth/verify {email, code}` returns a bearer token, which the app
   keeps in localStorage. It also sets the cookie. A code allows 5 tries.
5. **Sessions** last 30 days from last use (rolling). `__Host-corvo` is HttpOnly, Secure,
   SameSite=Lax, and holds the session token plus an HMAC of it under the stack's
   `corvo/session-key` secret. The bearer token is `cv1.` plus the same value. Only SHA-256
   hashes of tokens are stored. Sign out with the page's button (`POST /auth/signout`), or
   for an account everywhere with `corvo accounts signout <email>`. Rotating
   `corvo/session-key` signs everyone out.

**Security:**
- Link tokens, codes, invite codes and cookie signatures are compared with
  `hmac.compare_digest`.
- Links and codes are deleted as they're used (DynamoDB conditional deletes, so two
  tabs can't both use one).
- `next` is chosen when the email is asked for, stored with the token, and kept only if
  it's a plain path on this site (`safe_next`). Anything else becomes `/`.
- Cookie-authenticated POSTs must come from the site's own origin.

Tests: `tests/test_accounts.py`.

### Abuse limits (`[accounts]` in `infra/corvo.cloud.toml`)

- At most **5 sign-in emails per address an hour**, and **20 per IP an hour**. Both are
  counted before the address is looked up.
- At most **100 sign-in emails a day** in all. This is an abuse cap, far under SES's
  quota (50,000 a day since production access).
- 30 code tries per IP an hour.
- **Turnstile** on the form when `TURNSTILE_SITE_KEY` and `TURNSTILE_SECRET` are in the
  `corvo/api-keys` secret. Without them, the form has no challenge.
- **No mail to addresses that bounced (permanently) or complained.** The SES events reach
  `MailEventsHandler`, which records the address and alerts Alex. To undo:
  `corvo accounts unsuppress <email>`, plus `aws sesv2 delete-suppressed-destination` if
  SES's own list has it too.
- **The same reply whether or not an address has an account:** "If that address can sign
  in, we've emailed it a sign-in link and code."
- The viewer's IP comes from CloudFront's `X-Forwarded-For`, which is trusted only when
  the request carries the origin secret header. A direct function-URL call counts by its
  source IP.

## Invites

```sh
corvo invite create --email learner@example.com --note "Sam"   # or no --email: anyone with the link
corvo invite create --uses 3 --expires 7d --note "Spanish class"
corvo invite list            # open invites; --all for used, expired, revoked
corvo invite revoke <id>
```

The link is `https://heycorvo.com/join/<code>`. The invitee opens it and enters their email.
They get the sign-in email, and signing in **creates the account**. The account is marked
with the invite it came from, and course creation is turned on for it: its course list
offers **Set up your course**, the in-app intake (below). Each use makes one account (an
atomic counter), and an invite with `--email` works only for that address. There is no
other way to sign up.

### If SES is in the sandbox (production access since 2026-11; see DOMAIN.md)

SES has production access, so none of this happens now: invitees get the sign-in email
straight away, and `invite create` makes no SES identity. The code keeps the sandbox path
in case access is ever taken away. It keys off `ProductionAccessEnabled`
(`sesv2 get-account`), read live, so it would switch back on by itself. In the sandbox:

- `invite create --email x` makes `x` an SES identity, so AWS sends them a verification
  email (from no-reply-aws@amazon.com). The invitee has to click it; the CLI prints a
  reminder to tell them.
- For an invite without `--email`, the page does the same when they enter their address.
  It says: "check your inbox for an email from Amazon Web Services and click the link in
  it. Then come back here and press Send again."
- `invite list` shows each address as "waiting for email verification" until SES reports
  it verified. AWS's verification link lasts 24 hours; after that, asking again on the page
  makes a new one.
- Sign-in mail goes only to verified addresses. One invite use can have at most 3
  addresses waiting (an abuse cap), so a link can't be used to send AWS mail to many people.
- The sandbox allows 200 emails a day, above the daily cap (100).

## Setting up a course in the app (the intake)

A signed-in account with course creation opens `/new` (the course list links it): a chat
that finds the learner's goals and level, then the proposal as a form, then **Start**.
The code is `src/corvo/intake/web.py` (the conversation engine is `intake/engine.py`, the
same one `corvo intake` uses); the routes are `/intake…` in `aws_lambda.api`.

| step | what happens |
|---|---|
| `POST /intake {lang, name?}` | one active intake per account (`USER.intake`); the opening message |
| `POST /intake/<id>/turn {text}` | one model call per reply; a listen/respond probe's clip is made in the same request and served at `/intake/<id>/audio/<n>` |
| `POST /intake/<id>/propose` | after ~20 replies or ~10 probes, or when the learner taps "Finish now" |
| `POST /intake/<id>/accept {proposal}` | the edited proposal (validated) becomes a course |
| `POST /intake/<id>/abandon` | "Start over" |

- **State:** DynamoDB `INTAKE#<id>` (who, status, turns, probes, cost, course) and
  storage `intakes/<id>/session.json` (`IntakeSession.to_dict()` plus every call's usage)
  and `intakes/<id>/P<n>.mp3`. A step holds the intake (`busy_until`) so a double tap
  can't run two model calls; if the connection drops (CloudFront gives up after 60 s,
  the Lambda after 90 s), the page polls `GET /intake/<id>` until it's done.
- **Money:** before every model call, the account's monthly cap and the total cap are
  checked (`spend.account_verdict`). An intake's cost counts toward its account until
  Start; then the same usage goes into the course's `cost.jsonl` (lesson "intake").
  Over a cap the page says so (402) and Alex gets the usual one alert.
- **Start** writes `courses/<name>/course.toml` to storage, with a private
  `feeds/<random>` prefix served at `https://heycorvo.com/feeds/…`, `[schedule] enabled`,
  and the form's `[lesson]`, `[schedule]` and `[review]`; marks the known grammar and
  words and queues the topics in the course state; saves the transcript as
  `courses/<name>/intake/<stamp>.json`; records the account as owner (`COURSE#<name>`,
  source "app") and adds the course to its list; and queues the first lesson. The page
  goes to the course with its podcast links open. Course names are
  `<email name>-<lang>` (`-2`, `-3`, … if taken).
- **App courses on AWS:** their `course.toml` isn't in the image. The Lambdas copy it from
  storage when they need it (`aws_lambda.course_cfg`, re-read at most once a minute), and
  the dispatcher lists them from the `COURSE#` items.
- **App courses on your machine:** `corvo --course <name> …` (`cloud status`, `state
  show`, `queue list`, …) fetches a missing `courses/<name>/course.toml` from storage
  (`config.sync_app_course`). The storage comes from corvo.toml's `[storage] url`, else
  `CORVO_STORAGE_URL`, else the one `[storage] url` your hand-made local courses'
  course.toml files name, else the one storage your fetched copies came from (their
  header; e.g. alex-es is found through sasmith-ja's copy now that no course is
  bundled); the copy gets that `[storage]` added at the end unless it has one.
  Its header says where it came from and that storage is the source of truth. Each run
  checks storage again and updates the copy when the app's settings page changed it.
  Corvo refuses a copy that was edited locally (make the change in the app, or
  `aws s3 cp` it to storage, then delete the local file), and keeps using the copy, with a
  warning, when storage can't be reached. Courses with no fetched-copy header are never
  touched.
- **Limits:** `[accounts] max_courses` (default 2) courses per account (the admin has
  none; `corvo accounts max-courses <email> <n>` overrides it for one account); an intake
  untouched for `intake_idle_hours` (24) stops blocking a new one.

```sh
corvo cloud intakes [--email x]          # recent intakes: replies, probes, cost, outcome
corvo cloud intakes --show <id>          # the conversation, probes and proposal
corvo cloud intakes --delete <id>        # drop an intake's record and files
corvo cloud delete-course <name> --yes   # an app-made course: storage, feed, owner, lists
corvo cloud retire-course <name> --yes --archive <dir>  # a bundled course, the same (then deploy)
```

Tests: `tests/test_intake_web.py` (a scripted model drives a whole intake through the API,
Start makes the course, and a worker makes its first lesson into its feed).

## Accounts

```sh
corvo accounts list                       # courses, owned courses, invite, sessions
corvo accounts add <email> --course alex-zh [--own]
corvo accounts remove <email>             # and signs them out
corvo accounts signout <email>
corvo accounts migrate [--dry-run]        # once: the old users/*.json → accounts;
                                          # courses with no owner → admin_email (Alex)
```

An account **owns** courses (`COURSE#<name>` items). Spend counts toward the owner, and
courses with no recorded owner belong to `admin_email` (Alex). An account can **open**
the courses in its `courses` list.

**Hiding and deleting (in the app).** The 👁 on a course row (or "Hide from my list" on
its settings page) puts it in the account's `hidden_courses`; the list shows it under
"Hidden courses", with Show to bring it back. It's per account and loses nothing. A
course that some account lists and *every* account listing it has hidden gets no new
lessons from the schedule (`Accounts.unwatched`, checked in `dispatch`); a course no
account lists (a feed-only one like learner-es) is never paused this way, and a run asked for
by name still goes. The settings page's "Delete this course…" (two taps) deletes an
**app-made** course for good, for its owner or the admin only: the same as
`corvo cloud delete-course` (`cloud.delete_app_course`: storage, feed, owner, every
list). Bundled courses can't be deleted from the app. Routes: `POST
/courses/<c>/hide {"hidden": bool}`, `POST /courses/<c>/delete {"confirm": "<c>"}`; tests
in `tests/test_hide_delete_courses.py`.

### The old Cognito sign-in (removed)

Until 2026-10-26 the page signed in with a Cognito user pool's forgot-password code, and
`corvo cloud user` kept `users/<email>.json`. After Alex signed in the new way on desktop
Safari (link) and the iPhone home-screen app (code), the pool, its trigger Lambda,
`auth.py` and `cloud user` were removed. A Cognito ID token is now just a bad bearer
(401). `users/*.json` stays in storage, read only by `corvo accounts migrate`. Use
`corvo accounts add|remove` (or an invite) instead of `cloud user`.

The operator policy no longer has any Cognito actions. The CloudFormation execution
policy keeps its `SignInUserPool*` statements only for targets with `"user_pool": true`
in `infra/targets.local.json`. That's just the old `comenius` target, whose `Comenius` stack
still has the pool (`us-east-2_uUvWDQc1k`) and its SignInEmail trigger; CloudFormation
needs those actions to update or delete it. Once that stack is torn down, drop the flag,
then the two statements from `cfn-execution-policy.json`. `CorvoCfnExecution` and
`CorvoOperator` come without them (applied by `infra/iam/setup.sh corvo`).

## Spending caps

```sh
corvo spend                    # this month: per course (LLM / voices), per account, total
corvo spend --month 2026-10
corvo spend cap <email> 20     # one account's own cap; `default` to go back
corvo --course alex-es cloud status   # includes a spend line
```

- Spend is priced from each course's `cost.jsonl` with the tables in `spend.py`:
  - Anthropic per model per MTok (input, output, cache write, cache read)
  - Polly generative $30 and Azure neural $16 per million characters
  - ElevenLabs: see below; overage at $300 per million (the Creator plan's rate)
  - an unknown model or voice is priced as the dearest
- Months are in UTC.
- Caps (`[spend]` in `infra/corvo.cloud.toml`; deploy to change them):
  - `account_monthly_usd = 10`: every course an account owns, together
  - `total_monthly_usd = 50`: every course
- **The dispatcher and the worker** check before queueing and before any LLM call. The
  worker checks again between the LLM and the voices.
- **Over a cap:**
  - The course's status becomes `capped` and nothing more is spent on it. A lesson
    caught between the LLM and the voices is kept under `courses/<c>/capped/` and isn't
    published.
  - Alex gets **one** alert per month and scope (an account, or `total`). The marker is
    in `spend/alerts/<month>/` in storage.
  - The learner's page shows: "New lessons are paused for the rest of the month.
    Everything you have is still here: keep listening and reviewing your cards."
- When the month turns or the cap is raised, the next dispatch clears `capped`.

Tests: `tests/test_spend.py`.

### ElevenLabs: prepaid quota is $0 marginal

The ElevenLabs subscription is prepaid: its monthly character quota costs the same used
or not. So characters **within the quota cost $0** in spend and the caps; only
characters **beyond it** are priced, at the overage rate.

- After every render that used ElevenLabs, `cost.log_tts` reads
  `GET /v1/user/subscription` (`character_count`, `character_limit`,
  `next_character_count_reset_unix`; needs the key's `user_read` permission) and adds to
  the entry: `quota_used`, `quota_limit`, `quota_reset`, and `overage_characters` =
  min(characters, quota_used − quota_limit), at least 0. The count already includes the
  render's characters, so a render that crosses the limit is priced only for its part
  past it.
- `spend.entry_usd` prices `overage_characters` for an ElevenLabs entry. `characters`
  stays in every entry, so usage is still visible (`corvo cost`, the cost log), and
  `cloud status` shows the quota left and its reset date.
- If the quota can't be read (no `user_read`, a network error), the field is left out
  and the entry is priced in full, erring high. Entries logged before this change are
  priced in full too.
- The quota is per ElevenLabs account, shared by every course (and any use outside
  Corvo); the reading counts all of it. Two renders at the same moment can split the
  crossing slightly wrong, which doesn't matter at this scale.
- Estimates made before any work (an intake, a language pack) still price ElevenLabs
  in full.

Tests: `tests/test_spend.py` (quota pricing).

### Provider-side limits (Alex, in each console)

These are backstops in case the code's caps fail:

- **Anthropic:**
  1. At console.anthropic.com, go to **Settings → Workspaces → Create workspace** and
     name it "Corvo".
  2. In the workspace, open **Limits** and set a **monthly spend limit**, e.g. $40.
     Requests over it fail rather than bill.
  3. Under **API keys**, create a key in that workspace.
  4. Put it in the secret:
     `aws secretsmanager put-secret-value --secret-id corvo/api-keys …`, as
     `ANTHROPIC_API_KEY`, keeping the other keys. Then retire the old key.
- **Azure (Speech):**
  1. At portal.azure.com, go to **Cost Management + Billing → Budgets → Add**.
  2. Set the scope to the subscription (or the Speech resource's resource group), the
     reset period to Monthly, and the amount to e.g. $10.
  3. Add alerts at 80% and 100% of actual cost, to the admin's address.

  Azure budgets only alert; they don't stop spending. The cap in code is what pauses.
- **ElevenLabs:** under **Subscription**, turn off **usage-based billing**, so running out
  of credits stops synthesis instead of billing overage. The pool already drops a
  provider that's out of credits.
- **AWS:** the account budget `corvo-monthly` ($25, with its stop action) from
  AWS-ACCOUNT.md covers Polly, Lambda and the rest.

## Turnstile (Alex, once)

1. At dash.cloudflare.com, go to **Turnstile → Add widget**. Name it "Corvo sign-in", add
   the hostname `heycorvo.com`, choose the Managed mode, and leave pre-clearance off.
2. Add the **site key** and **secret key** to the `corvo/api-keys` secret as
   `TURNSTILE_SITE_KEY` and `TURNSTILE_SECRET`.
3. Lambdas read the secret when a container starts. To use it at once, redeploy, or
   update any Web environment variable.
