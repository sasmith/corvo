# heycorvo.com

The page and the podcast feeds are served at **https://heycorvo.com**, and SES sends
mail from **login@heycorvo.com**. All of it is in the corvo-prod account.

| what | where |
|------|-------|
| domain + hosted zone | Route 53 Domains (registered in corvo-prod); auto-renew, transfer lock |
| certificate | ACM in **us-east-1** (CloudFront needs that region), apex + www, DNS-validated: stack `CorvoCert` |
| CloudFront | stack `Corvo`. `/*` → the Web function URL; `/feeds/*` → the data bucket's `feeds/` prefix |
| DNS | A/AAAA aliases for apex and www → the distribution. www redirects to the apex (a CloudFront Function, 301) |
| mail | SES domain identity heycorvo.com (us-east-2), Easy DKIM, MAIL FROM `mail.heycorvo.com`, configuration set `Corvo-Mail` |

Settings are in `infra/targets.local.json` (gitignored; template
`infra/targets.example.json`) under `targets.corvo.domain`:

```json
"domain": {
  "name": "heycorvo.com",
  "zone_id": "Z…",              // the hosted zone the registration made
  "certificate_arn": "arn:aws:acm:us-east-1:…",   // the CorvoCert stack's output
  "dmarc_rua": "dmarc@example.com",   // where DMARC aggregate reports go
  "mail_test_recipients": [],   // only if SES is in the sandbox: addresses the stack verifies
  "enforce_origin": false       // true: the function URL redirects/refuses direct requests
}
```

The site goes up in steps: the stacks read these fields. With no `zone_id` there's no
`CorvoCert`. With no `certificate_arn` the main stack has no site.

## The page behind CloudFront

- **The page's origin is the function URL, with a shared secret header**, not origin
  access control (OAC). OAC for Lambda URLs signs the request in the `Authorization`
  header, but the page already uses that header for its sign-in token. OAC would also
  need the browser to send a SHA-256 of every POST body. Instead, CloudFront adds
  `x-corvo-origin: <secret>` (the secret `corvo/origin-header`, generated). When
  `enforce_origin` is on, `aws_lambda.api` sends a direct GET to the same path on
  heycorvo.com (308) and refuses other direct requests (403).
- **Caching.** The page and the API aren't cached. The cache policy has max TTL 1 s,
  with `Authorization` and all cookies in the key; that's the only way to forward
  `Authorization` on GETs. The replies say `no-store` or `private, no-cache`, which
  CloudFront never caches. `feed.xml` gets 60 s (up to 5 min). Episodes, PDFs, decks
  and card clips get 7 days (up to a year): clip names are content hashes, and
  episodes don't change once they're published.
- **Feeds.** `/feeds/<prefix>/…` maps to the key `feeds/<prefix>/…` in the data bucket.
  The bucket isn't public once the site is on. Its policy lets only this distribution
  (`AWS:SourceArn`) get `feeds/*`. The private prefix is still the only secret.
- Feed responses carry `Access-Control-Allow-Origin: *` (the managed SimpleCORS
  policy), so the page and web players can fetch them.

## Feeds on the domain

A course's feed is at `https://heycorvo.com/feeds/<private prefix>/feed.xml`. In its
`course.toml`:

```toml
[feed]
bucket = "corvo-data-<corvo-prod-id>-us-east-2"
region = "us-east-2"
prefix = "feeds/<private prefix>"
base_url = "https://heycorvo.com/feeds/<private prefix>"
```

**Legacy feed mirrors were retired on 2026-12-19.** alex-es's feed moved here from the old
account's bucket; for a while every publish also wrote a copy there (`[[feed.mirrors]]` in
its course.toml, with `<itunes:new-feed-url>` pointing here). Once Alex's podcast app
followed the heycorvo.com feed, the mirror setting, the code that wrote it, and the
worker's grant on the old bucket were removed. The old bucket and its policy statement
stay in the personal account for a few weeks as a fallback, then go by hand. A feed now
lives only in the stack's bucket; a leftover `mirrors` key in a course.toml is ignored.

## Mail

- Easy DKIM: three CNAMEs in the zone (the stack makes them).
- MAIL FROM `mail.heycorvo.com`: an MX to `feedback-smtp.us-east-2.amazonses.com` and SPF
  `v=spf1 include:amazonses.com ~all`. The apex has the same SPF.
- DMARC `_dmarc`: `v=DMARC1; p=none; fo=1; rua=mailto:<dmarc_rua>`. Report
  senders should check that the rua address's domain allows reports for heycorvo.com,
  and a free-mail domain doesn't,
  so some will skip sending them. A free DMARC report service is the fix if the reports
  start to matter.
- The configuration set `Corvo-Mail` sends bounces, complaints, rejects and rendering
  failures to the `MailEvents` SNS topic. Its subscriber, the `MailEventsHandler`
  Lambda, stops sign-in mail to addresses that bounce or complain and alerts Alex
  (ACCOUNTS.md). SES's suppression list is on for bounces and complaints, both for the
  account and for the configuration set.
- The Web, Worker and Dispatcher functions get `CORVO_MAIL_FROM=login@heycorvo.com` and
  `CORVO_MAIL_CONFIGURATION_SET`. The boundary allows `ses:SendEmail` only from
  `*@heycorvo.com`.
- **Production access** since 2026-11 (below): SES sends to any address, up to 50,000 a
  day and 14 a second. If it were ever back in the sandbox, SES would send only to
  verified addresses; the stack verifies `mail_test_recipients` (each gets a link to click).

Test (operator profile):

```sh
AWS_PROFILE=corvo-operator aws sesv2 send-email --region us-east-2 \
  --from-email-address login@heycorvo.com --configuration-set-name Corvo-Mail \
  --destination ToAddresses=admin@example.com \
  --content 'Simple={Subject={Data=Corvo test},Body={Text={Data=Hello from heycorvo.com}}}'
```

In Gmail, open the message and use **Show original**: SPF, DKIM and DMARC should all say `PASS`.

## Setting it up

1. **Alex: register the domain** (corvo-admin; about $16 a year). See "Admin commands" below.
2. **Alex: the IAM batch.** `infra/iam/setup.sh corvo` updates the policies. It adds
   `CorvoCfnExecutionSite` (CloudFront, ACM, Route 53, SES; a second policy because
   one managed policy holds at most 6 KB) and bootstraps CDK in us-east-1.
   Route 53 access is limited to the zone in `infra/targets.local.json` (any zone until it's set,
   still only for heycorvo.com names), and SES to the domain and `mail_test_recipients`
   identities. After changing either, re-render and apply the policy (step 2 again, or
   `aws iam create-policy-version ... --set-as-default` on the rendered
   `cfn-execution-site-policy.json`).
3. Put the zone id into `infra/targets.local.json`, then `infra/deploy.sh corvo CorvoCert`. Put
   its `CertificateArn` output into `infra/targets.local.json`.
4. `infra/deploy.sh corvo`: the distribution, records, SES, and the page's settings.
5. Check https://heycorvo.com, then copy the feeds and switch the courses (above).
6. Turn on `enforce_origin` and deploy.
7. SES production access (below).

### Admin commands (corvo-admin)

```sh
aws sso login --profile corvo-admin
export AWS_PROFILE=corvo-admin

# 1. register: fill in the contact, then run
cat > "$TMPDIR/heycorvo-contact.json" <<'EOF'
{"FirstName": "Alex", "LastName": "Smith", "ContactType": "PERSON",
 "AddressLine1": "<street>", "City": "<city>", "State": "<state, e.g. CA>",
 "CountryCode": "US", "ZipCode": "<zip>", "PhoneNumber": "+1.<10 digits>",
 "Email": "admin@example.com"}
EOF
C="file://$TMPDIR/heycorvo-contact.json"
aws route53domains register-domain --region us-east-1 --domain-name heycorvo.com \
  --duration-in-years 1 --auto-renew \
  --admin-contact "$C" --registrant-contact "$C" --tech-contact "$C" \
  --privacy-protect-admin-contact --privacy-protect-registrant-contact --privacy-protect-tech-contact
# → {"OperationId": "…"}. Then click the verification link ICANN emails to the contact address.

# 2. IAM (any time)
infra/iam/setup.sh corvo
```

Once `aws route53domains get-operation-detail --region us-east-1 --operation-id <id>`
says `SUCCESSFUL`, the agent turns on the transfer lock and checks auto-renew:
`enable-domain-transfer-lock` and `get-domain-detail`.

### SES production access

This is submitted with `aws sesv2 put-account-details` (corvo-admin) once heycorvo.com
loads, so the reviewer can see the site:

```sh
aws sesv2 put-account-details --region us-east-2 --production-access-enabled \
  --mail-type TRANSACTIONAL --website-url https://heycorvo.com --contact-language EN \
  --additional-contact-email-addresses <your address> \
  --use-case-description "$(cat <use-case text file>)"
```

The use-case text (and the later appeal) was written for this account and isn't kept in
the repo: describe the mail types, volume, opt-in, and bounce and complaint handling.
AWS answers by email to the account's address and on the case in Support Center,
usually within a day.

**Status: GRANTED (2026-11).** Production access is on, on the same Support case.
Confirmed 2026-11-12 with `aws sesv2 get-account`:
`ProductionAccessEnabled: true`, 50,000 messages a day, 14 a second, `EnforcementStatus:
HEALTHY`, and account-level suppression for BOUNCE and COMPLAINT. The same day the
per-person email identities made for the sandbox (Alex's address and three invitees')
were deleted; `heycorvo.com` is the only identity left.

What production access changed: the code reads `ProductionAccessEnabled` live
(signin.py, `corvo invite`), so invitees no longer get an AWS verification email, and
`invite create` makes no SES identity. The sandbox path is still in the code in case
access is ever taken away. The sign-in caps (100 emails a day, 3 waiting addresses per
invite use) stay as abuse caps (ACCOUNTS.md); they aren't SES limits.

**History (2026-10-26): denied.** The first request was submitted 17:03 PT with
that use-case text, and AWS denied it the same day. Alex chose to stay in the sandbox
for a while. In the sandbox (200 messages a day, 1 a second, verified recipients only):

- `corvo invite create --email <address>` (or the invite page) made the invitee's
  address an SES identity. They had to click the verification link AWS emailed them
  before sign-in mail could reach them (ACCOUNTS.md, "If SES is in the sandbox").
  `mail_test_recipients` was only for Alex's own test address.
- Sign-in mail comes from `login@heycorvo.com` (signin.py). (The old Cognito pool and
  its default sender are gone.)
