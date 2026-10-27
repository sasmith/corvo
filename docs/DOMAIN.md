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

Settings are in `infra/targets.json` under `targets.corvo.domain`:

```json
"domain": {
  "name": "heycorvo.com",
  "zone_id": "Z…",              // the hosted zone the registration made
  "certificate_arn": "arn:aws:acm:us-east-1:…",   // the CorvoCert stack's output
  "dmarc_rua": "admin@example.com",
  "mail_test_recipients": ["admin@example.com"],   // verified while SES is in the sandbox
  "mail_verified_outside_stack": ["admin@example.com"],  // already an SES identity: the stack skips it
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
bucket = "corvo-data-123456789012-us-east-2"
region = "us-east-2"
prefix = "feeds/<private prefix>"
base_url = "https://heycorvo.com/feeds/<private prefix>"
```

**A feed that moves** (Alex's alex-es, from the old account's bucket) keeps its old copy
as a *mirror*. Every publish writes both, with the same episodes and GUIDs, each with its
own file URLs:

```toml
[[feed.mirrors]]
bucket = "comenius-111111111111-us-east-2-an"
region = "us-east-2"
prefix = "00000000-0000-0000-0000-000000000000"
moved = true     # only once the new URL serves the same items
```

`moved = true` adds `<itunes:new-feed-url>` to the old copy, so podcast apps move the
subscription. Keep the mirror for about four weeks, then ask Alex before dropping it.

## Mail

- Easy DKIM: three CNAMEs in the zone (the stack makes them).
- MAIL FROM `mail.heycorvo.com`: an MX to `feedback-smtp.us-east-2.amazonses.com` and SPF
  `v=spf1 include:amazonses.com ~all`. The apex has the same SPF.
- DMARC `_dmarc`: `v=DMARC1; p=none; fo=1; rua=mailto:admin@example.com`. Report
  senders should check that gmail.com allows reports for heycorvo.com, and it doesn't,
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
- **Sandbox:** until production access is granted, SES sends only to verified
  addresses. The stack verifies `mail_test_recipients` (each gets a link to click).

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
   Route 53 access is limited to the zone in `targets.json` (any zone until it's set,
   still only for heycorvo.com names), and SES to the domain and `mail_test_recipients`
   identities. After changing either, re-render and apply the policy (step 2 again, or
   `aws iam create-policy-version ... --set-as-default` on the rendered
   `cfn-execution-site-policy.json`).
3. Put the zone id into `targets.json`, then `infra/deploy.sh corvo CorvoCert`. Put
   its `CertificateArn` output into `targets.json`.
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
  --additional-contact-email-addresses admin@example.com \
  --use-case-description "$(cat docs/(not kept))"
```

The text is in [`(not kept)`]((not kept)). AWS answers by email to the
account's address and on the case in Support Center, usually within a day.

**Status (2026-10-26): DENIED.** Submitted 17:03 PT with `(not kept)`; AWS
denied it the same day, Support case **<support case>**. Alex chose to **stay in the
sandbox** for now and not reply to the case (it can be reopened later by replying to
that case in Support Center, or by resubmitting).

While in the sandbox (200 messages a day, 1 a second, verified recipients only):

- `corvo invite create --email <address>` (or the invite page) makes the invitee's
  address an SES identity. They must click the verification link AWS emails them before
  sign-in mail can reach them (ACCOUNTS.md, "SES sandbox"). `mail_test_recipients` is
  only for Alex's own test address now.
- Sign-in mail comes from `login@heycorvo.com` (signin.py). The old Cognito pool's codes
  still use Cognito's default sender, until the pool is removed.
