# Corvo's AWS accounts

Corvo runs in **corvo-prod**, a member account of an AWS Organization whose management
account is <old-account-id>, the standalone account Corvo (then Comenius) started in. Each
account is a *target* in `infra/targets.local.json` (gitignored: account ids, profiles and
addresses stay out of this public repo; template [`infra/targets.example.json`](../infra/targets.example.json)):

| target     | account        | stack      | data bucket                             | secret              | names    |
|------------|----------------|------------|-----------------------------------------|---------------------|----------|
| `comenius` | <old-account-id>   | `Comenius` | `comenius-data-<old-account-id>-us-east-2`  | `comenius/api-keys` | pre-rename, kept until teardown |
| `corvo`    | corvo-prod     | `Corvo`    | `corvo-data-<corvo-prod id>-us-east-2`  | `corvo/api-keys`    | Corvo    |

Everything account-specific derives from a target's `account`, `region` and `name`
([`infra/targets.py`](../infra/targets.py)): the stack, bucket and secret names, the CDK
bootstrap qualifier and toolkit stack, the IAM policies (rendered from
`infra/iam/templates/` by `setup.sh`), roles and AWS CLI profiles. The old target keeps
`legacy_names` (handlers `comenius.aws_lambda.*`, `COMENIUS_*` variables, "Comenius"
email text), so its updates stay image-only; the new one uses the Corvo names.

Alex's podcast feed used to live in the old account's bucket
`comenius-<old-account-id>-us-east-2-an`, and the corvo-prod worker mirrored it there across
accounts until 2026-12-19, when the mirror was retired (docs/DOMAIN.md). The worker no
longer has a grant on that bucket.

## Profiles

| profile          | what                                              | used for |
|------------------|---------------------------------------------------|----------|
| `corvo-admin`    | IAM Identity Center, permission set `CorvoAdmin` (AdministratorAccess) | `setup.sh`, `budget.sh`, anything else admin; Alex approves each batch |
| `corvo-deploy`   | role `corvo-deployer` (CorvoDeploy), from corvo-admin | `infra/deploy.sh corvo` |
| `corvo-operator` | role `corvo-operator` (CorvoOperator), from corvo-admin | local `corvo --course …` on S3 storage, `load_keys.py`, `invite` / `accounts`, invoking runs |
| `old-admin`     | old account, role `admin` with MFA                | old-account admin: the feed bucket policy, pausing the old schedule, teardown |
| `old-account`  | old account, an IAM user                      | reading the old data bucket |

All three corvo profiles come from one SSO login (`aws sso login --profile corvo-admin`),
so they separate what each command *may do*, not who holds credentials. The admin
approval gate is what keeps admin commands deliberate.

## Moving to corvo-prod

The order matters: the new stack goes up with alex-es paused, the old schedule stops, the
data is copied, and only then does alex-es start in the new account.

### 1. Alex: Organization, account, Identity Center (console)

1. Sign in to <old-account-id> as an administrator. **AWS Organizations → Create an
   organization** (all features). Confirm the verification email AWS sends.
2. **AWS accounts → Add an AWS account → Create an AWS account**: name `corvo-prod`,
   email an alias of your choice (e.g. `you+corvo-prod@example.com`), IAM role name
   left at `OrganizationAccountAccessRole`. Note the new 12-digit account id.
3. **IAM Identity Center → Enable** (organization instance, region **us-east-2**). In
   **Settings → Authentication → Multi-factor authentication**: prompt *every time they
   sign in*, and *require them to register an MFA device at sign-in*.
4. **Users → Add user** for yourself (admin@example.com). Accept the invitation email,
   set a password, register the MFA device.
5. **Permission sets → Create permission set → Predefined → AdministratorAccess**, named
   exactly **`CorvoAdmin`** (the deployer and operator roles trust
   `AWSReservedSSO_CorvoAdmin_*`). Session duration 4–12 hours as you like.
6. **AWS accounts → corvo-prod → Assign users or groups**: you, with `CorvoAdmin`.
7. On the laptop: `aws configure sso --profile corvo-admin` with the AWS access portal
   URL from the Identity Center dashboard, SSO region `us-east-2`, account corvo-prod,
   role `CorvoAdmin`, default region `us-east-2`. Then
   `aws sso login --profile corvo-admin` and check
   `aws sts get-caller-identity --profile corvo-admin` shows the corvo-prod account.
8. Put the account id in `infra/targets.local.json` (`targets.corvo.account`), or pass it on.

### 2. Admin batch (corvo-admin): set up the account

```sh
infra/iam/setup.sh corvo
```

Creates `CorvoBoundary`, `CorvoCfnExecution`, `CorvoDeploy`, `CorvoOperator`, the roles
`corvo-deployer` and `corvo-operator`, bootstraps CDK (`CDKToolkit-corvo`, qualifier
`corvo`, CloudFormation under CorvoCfnExecution), and writes the `corvo-deploy` and
`corvo-operator` profiles.

### 3. Deploy the new stack, keys, user (no admin)

```sh
# courses/alex-es/course.toml: [schedule] enabled = false   (bundled into the image)
infra/deploy.sh corvo
AWS_PROFILE=corvo-operator uv run python infra/load_keys.py --target corvo \
  ANTHROPIC_API_KEY ELEVENLABS_API_KEY AZURE_SPEECH_KEY      # the keys the old secret has
AWS_PROFILE=corvo-operator CORVO_STACK=Corvo uv run corvo accounts migrate   # (was: cloud user add)
```

Confirm the SNS subscription email for the new account's alerts.

### 4. Admin batch (old-admin): stop the old schedule, open the feed to the new worker

```sh
infra/pause-schedule.sh comenius          # old Comenius-Daily → DISABLED
```

At the migration this batch also added a statement to the old feed bucket's policy
(`infra/iam/feed-access.sh`, since removed with the feed mirror, 2026-12-19) that let only
`arn:aws:iam::<corvo-prod>:role/Corvo-WorkerServiceRole*` put and get objects under Alex's
feed prefix. That statement is still in the old bucket's policy, inert now that the worker
has no grant there; delete it by hand when the old bucket is retired.

### 5. Copy the data (no admin)

Two hops through the laptop (157 MB), so no bucket needs a cross-account read policy:

```sh
D=$TMPDIR/corvo-data
AWS_PROFILE=old-account  aws s3 sync s3://comenius-data-<old-account-id>-us-east-2/ "$D/"
AWS_PROFILE=corvo-operator aws s3 sync "$D/" s3://corvo-data-<id>-us-east-2/
# compare: object count and total size must match
AWS_PROFILE=old-account  aws s3 ls --recursive --summarize s3://comenius-data-<old-account-id>-us-east-2/ | tail -2
AWS_PROFILE=corvo-operator aws s3 ls --recursive --summarize s3://corvo-data-<id>-us-east-2/ | tail -2
```

### 6. Point the courses at the new bucket, start alex-es there

In every `courses/*/course.toml` that names the old data bucket, change
`comenius-data-<old-account-id>-us-east-2` to `corvo-data-<id>-us-east-2` (`[storage] url`,
and learner-es's `[feed] bucket`). alex-es keeps `[feed] bucket = "comenius-…-an"`. Set
alex-es back to `enabled = true` and `infra/deploy.sh corvo`. Local commands now need
`AWS_PROFILE=corvo-operator`.

### 7. Admin batch (corvo-admin): the budget

```sh
infra/budget.sh corvo 25        # $/month; alerts to the target's alert_email
```

### 8. Check

- `AWS_PROFILE=corvo-operator aws lambda invoke --function-name <DispatcherName> --payload '{"course": "alex-es", "force": true}' --cli-binary-format raw-in-base64-out /dev/stdout`
  makes a lesson in corvo-prod; it shows up in Alex's existing feed URL.
- The new `WebUrl` (stack output) signs in with an emailed code.

### 9. Later, when Alex says so: retire the old stack

Only after a week of healthy runs in corvo-prod, and only when Alex asks:

```sh
infra/deploy.sh comenius destroy     # comenius-deploy; CloudFormation deletes under ComeniusCfnExecution
```

Keep `comenius-<old-account-id>-us-east-2-an` (Alex's feed, with the corvo-prod statement)
until the feed has moved to heycorvo.com and subscribers have followed. The old data
bucket is RETAIN, so the destroy leaves it; delete it only when Alex says
(`aws s3 rb --force`, as old-admin). The old secret `comenius/api-keys` goes with the
stack (Secrets Manager keeps it 30 days, recoverable).

## The budget

`infra/budget.sh` makes a monthly COST budget `corvo-monthly` in corvo-prod:

- email alerts to the target's `alert_email` at **50%, 80% and 100% of actual** spend and at
  **100% of forecast** spend;
- a **budget action at 100% of actual** (automatic) that attaches the deny policy
  `CorvoBudgetStop` (`lambda:InvokeFunction`, `polly:SynthesizeSpeech`,
  `sqs:SendMessage`) to every IAM role of the Corvo stack. The schedule can't invoke the
  dispatcher, nothing can queue a lesson, and Polly calls fail, so lessons stop. The page
  still loads and Listened marks still save. The action runs as `corvo-budget-actions`,
  which may attach and detach only that policy, only on `Corvo-*` roles.

The budget covers AWS charges only; the Anthropic, ElevenLabs and Azure bills are
separate. Budgets are evaluated a few times a day, so the stop lags spend by hours.

Re-running `infra/budget.sh corvo <amount>` changes the amount and refreshes the role
list (do that after a deploy that adds roles).

The budget also trips the faster circuit breaker (docs/DEPLOY.md, "The limits"), which takes the
site down too. Lift both: the steps below, then `uv run python infra/guard.py reset corvo`.

### When the budget stops Corvo

You'll have the 100% email and an action email. To lift the stop:

```sh
export AWS_PROFILE=corvo-admin
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
aws budgets describe-budget-actions-for-budget --account-id $ACCOUNT --budget-name corvo-monthly \
  --query 'Actions[].[ActionId,Status]' --output text
# 1. raise the limit first, or the stop fires again on the next evaluation this month
infra/budget.sh corvo <new amount>
# 2. undo the action (detaches CorvoBudgetStop from the roles)
aws budgets execute-budget-action --account-id $ACCOUNT --budget-name corvo-monthly \
  --action-id <ActionId> --execution-type REVERSE_BUDGET_ACTION
```

If the reversal isn't offered (status not `EXECUTION_SUCCESS`), detach by hand:

```sh
for r in $(aws iam list-entities-for-policy --policy-arn arn:aws:iam::$ACCOUNT:policy/CorvoBudgetStop \
             --query 'PolicyRoles[].RoleName' --output text); do
  aws iam detach-role-policy --role-name $r --policy-arn arn:aws:iam::$ACCOUNT:policy/CorvoBudgetStop
done
```

Lessons missed while stopped are made by the next daily run (pacing catches up).

## The feed's move to heycorvo.com

Done. Alex's feed is served at `https://heycorvo.com/feeds/<prefix>/feed.xml` (CloudFront
in front of the corvo-prod data bucket). The old copy at
`https://comenius-<old-account-id>-us-east-2-an.s3.us-east-2.amazonaws.com/<prefix>/feed.xml`
carried `<itunes:new-feed-url>` pointing there and was mirrored on every publish until
2026-12-19, when Alex's podcast app had switched and the mirror was retired
(docs/DOMAIN.md). Corvo no longer writes to the old bucket. The bucket and its corvo-prod
policy statement stay for a few weeks as a fallback; retiring them is a manual step in the
old account (ask Alex first).
