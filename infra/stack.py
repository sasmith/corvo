"""CDK stack for scheduled lessons (docs/MULTIUSER.md, "Lambda constraints").

EventBridge Scheduler (daily) → dispatcher Lambda → SQS FIFO (group = course) →
worker Lambda (container image), one lesson per message. State, outputs, and the
TTS cache live under s3://<bucket>/data/; public feeds under s3://<bucket>/feeds/.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from aws_cdk import (
    Annotations,
    CfnOutput,
    Duration,
    IgnoreMode,
    RemovalPolicy,
    Size,
    Stack,
)
from aws_cdk import aws_certificatemanager as acm
from aws_cdk import aws_cloudfront as cloudfront
from aws_cdk import aws_cloudfront_origins as origins
from aws_cdk import aws_cloudwatch as cw
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_ecr_assets as ecr_assets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_lambda_event_sources as sources
from aws_cdk import aws_logs as logs
from aws_cdk import aws_route53 as route53
from aws_cdk import aws_route53_targets as r53_targets
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_scheduler as scheduler
from aws_cdk import aws_secretsmanager as sm
from aws_cdk import aws_ses as ses
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subs
from aws_cdk import aws_sqs as sqs
from constructs import Construct

REPO = Path(__file__).resolve().parent.parent
WORKER_TIMEOUT = Duration.minutes(15)  # Lambda's maximum; a lesson takes ~3 min
ORIGIN_HEADER = "x-corvo-origin"  # CloudFront → Web: proves a request came through the site


@dataclass(frozen=True)
class Site:
    """The public site (docs/DOMAIN.md), from infra/targets.local.json's `domain`."""

    domain: str  # heycorvo.com
    zone_id: str  # its Route 53 hosted zone (made by the registration)
    certificate_arn: str  # us-east-1, for apex and www (the <Name>Cert stack)
    dmarc_rua: str | None = None  # where DMARC aggregate reports go
    mail_test_recipients: tuple[str, ...] = ()  # only needed if SES is in the sandbox
    enforce_origin: bool = False  # direct function-URL requests: redirect/refuse

    @property
    def url(self) -> str:
        return f"https://{self.domain}"

    @property
    def mail_from(self) -> str:
        return f"login@{self.domain}"


class CertStack(Stack):
    """The site's certificate (apex + www), in us-east-1 where CloudFront wants it."""

    def __init__(self, scope: Construct, construct_id: str, *, domain: str, zone_id: str, **kw):
        super().__init__(scope, construct_id, **kw)
        zone = route53.PublicHostedZone.from_public_hosted_zone_attributes(
            self, "Zone", hosted_zone_id=zone_id, zone_name=domain
        )
        cert = acm.Certificate(
            self,
            "Site",
            domain_name=domain,
            subject_alternative_names=[f"www.{domain}"],
            validation=acm.CertificateValidation.from_dns(zone),
        )
        CfnOutput(self, "CertificateArn", value=cert.certificate_arn)


# A CloudFront Function on every behavior: www.<domain> → <domain>, path and query kept.
WWW_REDIRECT = """
function handler(event) {
  var req = event.request;
  var host = req.headers.host ? req.headers.host.value : "";
  if (host !== "www.APEX") return req;
  var parts = [];
  for (var k in req.querystring) {
    var q = req.querystring[k];
    var values = q.multiValue ? q.multiValue : [q];
    for (var i = 0; i < values.length; i++) {
      parts.push(values[i].value === "" ? k : k + "=" + values[i].value);
    }
  }
  var qs = parts.length ? "?" + parts.join("&") : "";
  return {
    statusCode: 301,
    statusDescription: "Moved Permanently",
    headers: { location: { value: "https://APEX" + req.uri + qs } },
  };
}
"""


class CorvoStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        data_bucket: str,
        secret_name: str,
        legacy_names: bool = False,
        alert_email: str | None = None,
        admin_email: str | None = None,
        extra_feeds: list[str] | None = None,
        operators: list[str] | None = None,
        schedule: str = "cron(0 6 * * ? *)",
        timezone: str = "America/Los_Angeles",
        site: Site | None = None,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)
        self._site_cfg = site
        # Corvo was called Comenius. A stack deployed before the rename (legacy_names)
        # keeps the old handler module (comenius.aws_lambda.*, via the comenius alias
        # package), COMENIUS_* env vars, descriptions and sign-in email until it is torn
        # down, so its updates stay image-only.
        pkg, env_prefix, brand = (
            ("comenius", "COMENIUS_", "Comenius") if legacy_names else ("corvo", "CORVO_", "Corvo")
        )
        self._brand = brand
        self._env_prefix = env_prefix
        self._secret_prefix = secret_name.split("/", 1)[0]

        def env_vars(**values: str) -> dict[str, str]:
            return {env_prefix + k: v for k, v in values.items()}

        # Bucket name is fixed so course.toml files can name it. With a site, feeds/ is
        # read through CloudFront only (origin access control) and nothing is public.
        public_feeds = site is None
        bucket = s3.Bucket(
            self,
            "Data",
            bucket_name=data_bucket,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            # Only feeds/* is public (bucket policy below); ACLs stay off.
            block_public_access=s3.BlockPublicAccess(
                block_public_acls=True,
                ignore_public_acls=True,
                block_public_policy=not public_feeds,
                restrict_public_buckets=not public_feeds,
            ),
            removal_policy=RemovalPolicy.RETAIN,
            # The lesson page keeps flashcard clips (feeds/*/media/) for offline review,
            # which needs it to read them: anonymous GETs from any origin, like the feed.
            # The speaking pilot's uploads (recordings.py) are signed PUTs from the page.
            cors=[
                s3.CorsRule(
                    allowed_methods=[s3.HttpMethods.GET, s3.HttpMethods.HEAD],
                    allowed_origins=["*"],
                    allowed_headers=["*"],
                    exposed_headers=["Content-Length", "Content-Range", "ETag"],
                    max_age=86400,
                ),
                s3.CorsRule(
                    allowed_methods=[s3.HttpMethods.PUT],
                    allowed_origins=[site.url] if site else ["*"],
                    allowed_headers=["content-type"],
                    exposed_headers=["ETag"],
                    max_age=3600,
                ),
            ],
            # A learner's raw recordings (recordings.py, data/recordings-raw/) go 90 days
            # after upload; their transcripts and scores (in the course's folder) stay.
            lifecycle_rules=[
                s3.LifecycleRule(
                    id="RecordingsRawAudio90Days",
                    prefix="data/recordings-raw/",
                    expiration=Duration.days(90),
                ),
                s3.LifecycleRule(
                    id="AbortIncompleteUploads",
                    abort_incomplete_multipart_upload_after=Duration.days(7),
                ),
            ],
        )
        # Podcast apps fetch feed.xml and episodes anonymously. The random per-course
        # prefix is the only secret, and listing the bucket is not allowed.
        if public_feeds:
            bucket.add_to_resource_policy(
                iam.PolicyStatement(
                    sid="PublicReadFeeds",
                    principals=[iam.AnyPrincipal()],
                    actions=["s3:GetObject"],
                    resources=[bucket.arn_for_objects("feeds/*")],
                )
            )

        # A JSON object of environment variables for the worker, e.g.
        # {"ANTHROPIC_API_KEY": "sk-ant-..."}. Set its value after deploying.
        secret = sm.Secret(
            self,
            "ApiKeys",
            secret_name=secret_name,
            description=f'{pkg} worker env vars as JSON, e.g. {{"ANTHROPIC_API_KEY": "..."}}',
            generate_secret_string=sm.SecretStringGenerator(
                secret_string_template="{}", generate_string_key="UNUSED_PLACEHOLDER"
            ),
        )

        alerts = sns.Topic(self, "Alerts", display_name=f"{pkg} alerts")
        if alert_email:
            alerts.add_subscription(subs.EmailSubscription(alert_email))

        dlq = sqs.Queue(
            self,
            "LessonsDLQ",
            fifo=True,
            retention_period=Duration.days(14),
            enforce_ssl=True,
        )
        queue = sqs.Queue(
            self,
            "Lessons",
            fifo=True,
            visibility_timeout=Duration.minutes(90),  # ≥ 6× the worker timeout (AWS advice)
            retention_period=Duration.days(4),
            dead_letter_queue=sqs.DeadLetterQueue(queue=dlq, max_receive_count=2),
            enforce_ssl=True,
        )

        image: dict = dict(
            directory=str(REPO),
            file="infra/Dockerfile",
            platform=ecr_assets.Platform.LINUX_ARM64,
            ignore_mode=IgnoreMode.DOCKER,  # honor .dockerignore when hashing the asset
        )
        if admin_email:  # [accounts] admin_email, kept out of the repo (infra/targets.py)
            image["build_args"] = {"CORVO_ADMIN_EMAIL": admin_email}
        env = env_vars(
            STORAGE_URL=f"s3://{bucket.bucket_name}/data",
            FEED_BUCKET=bucket.bucket_name,
            REGION=self.region,
            ALERT_TOPIC=alerts.topic_arn,
        )

        worker = lambda_.DockerImageFunction(
            self,
            "Worker",
            code=lambda_.DockerImageCode.from_image_asset(**image, cmd=[f"{pkg}.aws_lambda.work"]),
            architecture=lambda_.Architecture.ARM_64,
            memory_size=3008,
            ephemeral_storage_size=Size.gibibytes(4),
            timeout=WORKER_TIMEOUT,
            # QUEUE_URL: after a new lesson the worker queues its per-lesson extras
            # (aws_lambda.queue_extras) on the queue it consumes.
            environment={
                **env,
                **env_vars(SECRET_ARN=secret.secret_arn, QUEUE_URL=queue.queue_url),
            },
            log_group=self._logs("Worker"),
            description=f"{pkg}: make one lesson for one course",
        )
        worker.add_event_source(sources.SqsEventSource(queue, batch_size=1))
        self._worker = worker
        queue.grant_send_messages(worker)
        bucket.grant_read_write(worker)
        secret.grant_read(worker)
        alerts.grant_publish(worker)
        worker.add_to_role_policy(
            # DescribeVoices: the start-of-run key check (health.probe)
            iam.PolicyStatement(
                actions=["polly:SynthesizeSpeech", "polly:DescribeVoices"], resources=["*"]
            )
        )
        # Feeds that live outside this stack's bucket (e.g. a feed people already
        # subscribe to), as "bucket/prefix". The worker may write under the prefix only.
        if extra_feeds:
            worker.add_to_role_policy(
                iam.PolicyStatement(
                    actions=["s3:PutObject", "s3:GetObject"],
                    resources=[f"arn:aws:s3:::{f.strip('/')}/*" for f in extra_feeds],
                )
            )

        dispatcher = lambda_.DockerImageFunction(
            self,
            "Dispatcher",
            code=lambda_.DockerImageCode.from_image_asset(
                **image, cmd=[f"{pkg}.aws_lambda.dispatch"]
            ),
            architecture=lambda_.Architecture.ARM_64,
            memory_size=512,
            timeout=Duration.minutes(2),
            environment={
                **env,
                # SECRET_ARN: ELEVENLABS_API_KEY for the daily credit check (health.py)
                **env_vars(QUEUE_URL=queue.queue_url, SECRET_ARN=secret.secret_arn),
            },
            log_group=self._logs("Dispatcher"),
            description=f"{pkg}: queue lessons for courses that are due",
        )
        bucket.grant_read_write(dispatcher)  # writes providers.json (credit check)
        secret.grant_read(dispatcher)
        queue.grant_send_messages(dispatcher)
        alerts.grant_publish(dispatcher)

        # Accounts, invites, sign-in tokens, sessions, rate limits and suppressed
        # addresses (src/corvo/accounts.py). Kept if the stack goes: accounts outlive it.
        accounts = dynamodb.Table(
            self,
            "Accounts",
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="sk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="ttl",
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            removal_policy=RemovalPolicy.RETAIN,
        )
        self._accounts = accounts
        accounts_env = env_vars(ACCOUNTS_TABLE=accounts.table_name)
        for fn in (worker, dispatcher):  # spending caps: course owners, account caps
            for k, v in accounts_env.items():
                fn.add_environment(k, v)
            accounts.grant_read_data(fn)

        # The learner's page and its small API (aws_lambda.api), on a function URL. Two
        # ways in: email sign-in (a session cookie or bearer token, signin.py), or a
        # course's private link /c/<course>#t=<token> (the token in storage).
        web = lambda_.DockerImageFunction(
            self,
            "Web",
            code=lambda_.DockerImageCode.from_image_asset(**image, cmd=[f"{pkg}.aws_lambda.api"]),
            architecture=lambda_.Architecture.ARM_64,
            memory_size=1024,
            # An intake step is a model call (a proposal can take ~30 s), and a probe's
            # clip is synthesized in the same request (intake/web.py).
            timeout=Duration.seconds(90),
            environment={
                **env,
                **env_vars(
                    QUEUE_URL=queue.queue_url,
                    # TURNSTILE_SITE_KEY / TURNSTILE_SECRET for the sign-in form
                    SECRET_ARN=secret.secret_arn,
                ),
                **accounts_env,
            },
            log_group=self._logs("Web"),
            description=f"{pkg}: lesson page and Listened marks",
        )
        bucket.grant_read_write(web)
        queue.grant_send_messages(web)
        secret.grant_read(web)
        accounts.grant_read_write_data(web)
        # The in-app intake speaks its listen probes through the voice pool.
        web.add_to_role_policy(
            iam.PolicyStatement(actions=["polly:SynthesizeSpeech"], resources=["*"])
        )
        web_url = web.add_function_url(auth_type=lambda_.FunctionUrlAuthType.NONE)

        # In-app feedback (src/corvo/feedback.py): the Web Lambda stores an item and
        # starts this one on it; it asks the model for proposals, applies whitelisted
        # course settings, and emails Alex. A schedule every 10 minutes picks up any item
        # an invocation missed (and retries failed emails).
        triage = lambda_.DockerImageFunction(
            self,
            "FeedbackTriage",
            code=lambda_.DockerImageCode.from_image_asset(
                **image, cmd=[f"{pkg}.aws_lambda.feedback_triage"]
            ),
            architecture=lambda_.Architecture.ARM_64,
            memory_size=1024,
            timeout=Duration.minutes(3),
            environment={**env, **env_vars(SECRET_ARN=secret.secret_arn), **accounts_env},
            log_group=self._logs("FeedbackTriage"),
            description=f"{pkg}: triage learners' feedback, apply whitelisted settings",
        )
        bucket.grant_read_write(triage)  # course settings, notes, the lessons' timelines
        secret.grant_read(triage)  # ANTHROPIC_API_KEY
        accounts.grant_read_write_data(triage)
        alerts.grant_publish(triage)
        triage.grant_invoke(web)
        web.add_environment(env_prefix + "FEEDBACK_FUNCTION", triage.function_name)
        self._triage = triage

        # Language requests (src/corvo/langreq.py): the Web Lambda records a Tier 1
        # request and starts this one; it drafts the pack, runs the voice, speech-to-text
        # and test-lesson gates in stages, and hands on to a fresh invocation of itself
        # when a stage wouldn't fit in what's left. The feedback sweep restarts a build
        # that stalled.
        langbuild = lambda_.DockerImageFunction(
            self,
            "LangBuild",
            code=lambda_.DockerImageCode.from_image_asset(
                **image, cmd=[f"{pkg}.aws_lambda.lang_build"]
            ),
            architecture=lambda_.Architecture.ARM_64,
            memory_size=3008,  # renders a whole test lesson, like the worker
            ephemeral_storage_size=Size.gibibytes(2),
            timeout=Duration.minutes(15),
            retry_attempts=0,  # a stage that fails is retried by the build itself
            environment={
                **env,
                **env_vars(SECRET_ARN=secret.secret_arn, LANGBUILD_SELF="1"),
                **accounts_env,
            },
            log_group=self._logs("LangBuild"),
            description=f"{pkg}: build a requested language pack and run its gates",
        )
        bucket.grant_read_write(langbuild)  # langreqs/, langs/, syllabus/
        secret.grant_read(langbuild)  # Anthropic, Azure and ElevenLabs keys
        accounts.grant_read_write_data(langbuild)
        alerts.grant_publish(langbuild)
        langbuild.add_to_role_policy(
            iam.PolicyStatement(actions=["polly:SynthesizeSpeech"], resources=["*"])
        )
        # It starts itself again for the next stage. Its own ARN in its own policy would
        # be a dependency cycle, so the statement names the stack's LangBuild functions.
        langbuild.add_to_role_policy(
            iam.PolicyStatement(
                actions=["lambda:InvokeFunction"],
                resources=[
                    f"arn:aws:lambda:{self.region}:{self.account}:function:"
                    f"{self.stack_name}-LangBuild*"
                ],
            )
        )
        for fn in (web, triage):
            langbuild.grant_invoke(fn)
            fn.add_environment(env_prefix + "LANGBUILD_FUNCTION", langbuild.function_name)
        # (A failed build's feedback item is emailed by the next feedback sweep: LangBuild
        # starting FeedbackTriage itself would make a dependency cycle with the above.)
        self._langbuild = langbuild
        sweep_role = iam.Role(
            self,
            "FeedbackSweepRole",
            assumed_by=iam.ServicePrincipal("scheduler.amazonaws.com"),
        )
        triage.grant_invoke(sweep_role)
        scheduler.CfnSchedule(
            self,
            "FeedbackSweep",
            description=f"{pkg}: triage or email any feedback an invocation missed",
            schedule_expression="rate(10 minutes)",
            flexible_time_window=scheduler.CfnSchedule.FlexibleTimeWindowProperty(mode="OFF"),
            target=scheduler.CfnSchedule.TargetProperty(
                arn=triage.function_arn,
                role_arn=sweep_role.role_arn,
                input="{}",
                retry_policy=scheduler.CfnSchedule.RetryPolicyProperty(maximum_retry_attempts=0),
            ),
        )

        invoke_role = iam.Role(
            self,
            "SchedulerRole",
            assumed_by=iam.ServicePrincipal("scheduler.amazonaws.com"),
        )
        dispatcher.grant_invoke(invoke_role)
        scheduler.CfnSchedule(
            self,
            "Daily",
            description=f"{pkg}: check every scheduled course once a day",
            schedule_expression=schedule,
            schedule_expression_timezone=timezone,
            flexible_time_window=scheduler.CfnSchedule.FlexibleTimeWindowProperty(mode="OFF"),
            target=scheduler.CfnSchedule.TargetProperty(
                arn=dispatcher.function_arn,
                role_arn=invoke_role.role_arn,
                input="{}",
                retry_policy=scheduler.CfnSchedule.RetryPolicyProperty(maximum_retry_attempts=2),
            ),
        )

        # Day-to-day use without the admin role: IAM users who run `corvo` locally
        # against S3 storage, set the API keys, and trigger runs.
        for name in operators or []:
            user = iam.User.from_user_name(self, f"Operator-{name}", name)
            bucket.grant_read_write(user)
            secret.grant_read(user)
            secret.grant_write(user)
            dispatcher.grant_invoke(user)
            worker.grant_invoke(user)

        # Failures the handlers can't report themselves (crashes, timeouts, DLQ).
        action = cw_actions.SnsAction(alerts)
        for name, metric in (
            ("DispatcherErrors", dispatcher.metric_errors(period=Duration.hours(1))),
            ("WorkerErrors", worker.metric_errors(period=Duration.hours(1))),
            ("WebErrors", web.metric_errors(period=Duration.hours(1))),
            ("FeedbackTriageErrors", triage.metric_errors(period=Duration.hours(1))),
            ("LangBuildErrors", langbuild.metric_errors(period=Duration.hours(1))),
            (
                "DeadLetters",
                dlq.metric_approximate_number_of_messages_visible(period=Duration.hours(1)),
            ),
        ):
            alarm = cw.Alarm(
                self,
                name,
                metric=metric,
                threshold=1,
                evaluation_periods=1,
                comparison_operator=cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
            )
            alarm.add_alarm_action(action)

        CfnOutput(self, "BucketName", value=bucket.bucket_name)
        CfnOutput(self, "SecretName", value=secret.secret_name)
        CfnOutput(self, "AlertTopic", value=alerts.topic_arn)
        CfnOutput(self, "QueueUrl", value=queue.queue_url)
        CfnOutput(self, "DispatcherName", value=dispatcher.function_name)
        CfnOutput(self, "WorkerName", value=worker.function_name)
        CfnOutput(self, "WebUrl", value=web_url.url)
        CfnOutput(self, "AccountsTable", value=accounts.table_name)

        if site:
            self._site(
                site,
                bucket,
                web,
                web_url,
                [web, worker, dispatcher, triage, langbuild],
                alerts,
                alert_email,
                image=image,
                env=env,
            )
            CfnOutput(self, "PublicUrl", value=site.url)

    def _site(
        self,
        site: Site,
        bucket: s3.Bucket,
        web: lambda_.Function,
        web_url: lambda_.FunctionUrl,
        functions: list[lambda_.Function],
        alerts: sns.Topic,
        alert_email: str | None,
        image: dict,
        env: dict[str, str],
    ) -> None:
        """heycorvo.com (docs/DOMAIN.md): CloudFront in front of the page (the Web
        function URL) and the feeds (the bucket's feeds/ prefix), DNS, and SES mail.

        The page's origin is the function URL with a shared secret header rather than
        origin access control: OAC signs requests in the Authorization header, which the
        page uses for its own sign-in token, and would need every POST body hashed by the
        browser. The function checks the header (aws_lambda.api) once enforce_origin is on.
        """
        zone = route53.PublicHostedZone.from_public_hosted_zone_attributes(
            self, "Zone", hosted_zone_id=site.zone_id, zone_name=site.domain
        )
        cert = acm.Certificate.from_certificate_arn(self, "SiteCert", site.certificate_arn)
        prefix = self._secret_prefix
        origin_secret = sm.Secret(
            self,
            "OriginHeader",
            secret_name=f"{prefix}/origin-header",
            description="Header value CloudFront adds to page requests (aws_lambda.api)",
            generate_secret_string=sm.SecretStringGenerator(
                exclude_punctuation=True, password_length=40
            ),
        )
        secret_value = origin_secret.secret_value.unsafe_unwrap()  # a dynamic reference
        web.add_environment(self._env_prefix + "ORIGIN_SECRET", secret_value)
        web.add_environment(self._env_prefix + "ENFORCE_ORIGIN", "1" if site.enforce_origin else "")
        # Signs session cookies and the app's bearer tokens (src/corvo/signin.py).
        # Rotating it signs everyone out.
        session_key = sm.Secret(
            self,
            "SessionKey",
            secret_name=f"{prefix}/session-key",
            description="Key that signs Corvo session cookies (aws_lambda.signin)",
            generate_secret_string=sm.SecretStringGenerator(
                exclude_punctuation=True, password_length=48
            ),
        )
        web.add_environment(
            self._env_prefix + "SESSION_KEY", session_key.secret_value.unsafe_unwrap()
        )
        # Sign-in mail from login@<domain>. If SES is ever in the sandbox again (production
        # access since 2026-11), each invitee's address is made an identity (AWS mails
        # them a link) and checked before mail goes out.
        identity_arn = f"arn:aws:ses:{self.region}:{self.account}:identity"
        web.add_to_role_policy(
            iam.PolicyStatement(
                actions=["ses:SendEmail"],
                resources=[
                    f"{identity_arn}/*",
                    f"arn:aws:ses:{self.region}:{self.account}:configuration-set/"
                    f"{self.stack_name}-Mail",
                ],
                conditions={"StringEquals": {"ses:FromAddress": site.mail_from}},
            )
        )
        web.add_to_role_policy(
            iam.PolicyStatement(
                actions=[
                    "ses:GetEmailIdentity",
                    "ses:CreateEmailIdentity",
                    "ses:DeleteEmailIdentity",
                ],
                resources=[f"{identity_arn}/*@*"],  # addresses only, never the domain
            )
        )
        web.add_to_role_policy(iam.PolicyStatement(actions=["ses:GetAccount"], resources=["*"]))
        # Feedback mail to Alex, from feedback@<domain> (aws_lambda.feedback_mailer); the
        # language builds send their "in beta" notice the same way.
        for sender in (self._triage, self._langbuild):
            sender.add_to_role_policy(
                iam.PolicyStatement(
                    actions=["ses:SendEmail"],
                    resources=[
                        f"{identity_arn}/*",
                        f"arn:aws:ses:{self.region}:{self.account}:configuration-set/"
                        f"{self.stack_name}-Mail",
                    ],
                    conditions={"StringEquals": {"ses:FromAddress": f"feedback@{site.domain}"}},
                )
            )
        for fn in functions:
            fn.add_environment(self._env_prefix + "PUBLIC_URL", site.url)
            fn.add_environment(self._env_prefix + "MAIL_FROM", site.mail_from)
        # Recording reports to the course's owner (aws_lambda._mail_report), from
        # recordings@<domain>, sent by the worker that processed the recording.
        worker = self._worker
        worker.add_to_role_policy(
            iam.PolicyStatement(
                actions=["ses:SendEmail"],
                resources=[
                    f"{identity_arn}/*",
                    f"arn:aws:ses:{self.region}:{self.account}:configuration-set/"
                    f"{self.stack_name}-Mail",
                ],
                conditions={"StringEquals": {"ses:FromAddress": f"recordings@{site.domain}"}},
            )
        )

        # The page and its API: nothing cached at the edge. The Authorization header is
        # only forwarded on GETs when it's in the cache key, so it is (max TTL 1 s; the
        # page's replies are no-store / private, no-cache, which CloudFront never caches).
        api_cache = cloudfront.CachePolicy(
            self,
            "ApiCache",
            comment="Corvo page and API: per-request (Authorization in the key)",
            default_ttl=Duration.seconds(0),
            min_ttl=Duration.seconds(0),
            max_ttl=Duration.seconds(1),
            header_behavior=cloudfront.CacheHeaderBehavior.allow_list("Authorization"),
            query_string_behavior=cloudfront.CacheQueryStringBehavior.all(),
            cookie_behavior=cloudfront.CacheCookieBehavior.all(),
            enable_accept_encoding_gzip=True,
            enable_accept_encoding_brotli=True,
        )
        feed_xml_cache = cloudfront.CachePolicy(
            self,
            "FeedXmlCache",
            comment="Corvo feed.xml: a minute, so new episodes show up soon",
            default_ttl=Duration.seconds(60),
            min_ttl=Duration.seconds(0),
            max_ttl=Duration.minutes(5),
            enable_accept_encoding_gzip=True,
            enable_accept_encoding_brotli=True,
        )
        media_cache = cloudfront.CachePolicy(
            self,
            "FeedMediaCache",
            comment="Corvo episodes, PDFs, decks and card clips: they don't change",
            default_ttl=Duration.days(7),
            min_ttl=Duration.seconds(0),
            max_ttl=Duration.days(365),
            enable_accept_encoding_gzip=True,
            enable_accept_encoding_brotli=True,
        )
        www = cloudfront.Function(
            self,
            "WwwRedirect",
            function_name=f"{self.stack_name}-WwwRedirect",
            comment=f"www.{site.domain} -> {site.domain}",
            runtime=cloudfront.FunctionRuntime.JS_2_0,
            code=cloudfront.FunctionCode.from_inline(WWW_REDIRECT.replace("APEX", site.domain)),
        )
        redirect = [
            cloudfront.FunctionAssociation(
                function=www, event_type=cloudfront.FunctionEventType.VIEWER_REQUEST
            )
        ]
        # 60 s, CloudFront's most without a quota increase: an intake's proposal can take
        # ~30 s. A request that runs longer still finishes in the Lambda; the page polls.
        page = origins.FunctionUrlOrigin(
            web_url,
            custom_headers={ORIGIN_HEADER: secret_value},
            read_timeout=Duration.seconds(60),
        )
        # An imported bucket, so the origin doesn't grant the distribution the whole
        # bucket; the statement below allows feeds/* only.
        feeds = origins.S3BucketOrigin.with_origin_access_control(
            s3.Bucket.from_bucket_name(self, "FeedsBucket", bucket.bucket_name)
        )

        def feed_behavior(cache: cloudfront.ICachePolicy) -> cloudfront.BehaviorOptions:
            return cloudfront.BehaviorOptions(
                origin=feeds,
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                allowed_methods=cloudfront.AllowedMethods.ALLOW_GET_HEAD_OPTIONS,
                cache_policy=cache,
                response_headers_policy=cloudfront.ResponseHeadersPolicy.CORS_ALLOW_ALL_ORIGINS,
                function_associations=redirect,
                compress=True,
            )

        dist = cloudfront.Distribution(
            self,
            "Site",
            comment=f"{site.domain}: the lesson page and podcast feeds",
            domain_names=[site.domain, f"www.{site.domain}"],
            certificate=cert,
            price_class=cloudfront.PriceClass.PRICE_CLASS_100,
            http_version=cloudfront.HttpVersion.HTTP2_AND_3,
            minimum_protocol_version=cloudfront.SecurityPolicyProtocol.TLS_V1_2_2021,
            default_behavior=cloudfront.BehaviorOptions(
                origin=page,
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                allowed_methods=cloudfront.AllowedMethods.ALLOW_ALL,
                cache_policy=api_cache,
                origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
                function_associations=redirect,
                compress=True,
            ),
            additional_behaviors={
                "/feeds/*/feed.xml": feed_behavior(feed_xml_cache),
                "/feeds/*": feed_behavior(media_cache),
            },
        )
        Annotations.of(dist).acknowledge_warning(
            "@aws-cdk/aws-cloudfront-origins:updateImportedBucketPolicyOac",
            "SiteReadsFeeds below grants the distribution feeds/* only",
        )
        bucket.add_to_resource_policy(
            iam.PolicyStatement(
                sid="SiteReadsFeeds",
                principals=[iam.ServicePrincipal("cloudfront.amazonaws.com")],
                actions=["s3:GetObject"],
                resources=[bucket.arn_for_objects("feeds/*")],
                conditions={"StringEquals": {"AWS:SourceArn": dist.distribution_arn}},
            )
        )
        target = route53.RecordTarget.from_alias(r53_targets.CloudFrontTarget(dist))
        for name, rid in ((None, "Apex"), ("www", "Www")):
            route53.ARecord(self, f"{rid}A", zone=zone, record_name=name, target=target)
            route53.AaaaRecord(self, f"{rid}Aaaa", zone=zone, record_name=name, target=target)

        # Mail from login@<domain>: Easy DKIM (CNAMEs in the zone), MAIL FROM
        # mail.<domain> (its MX and SPF), bounces and complaints to SNS.
        mail_events = sns.Topic(
            self, "MailEvents", display_name=f"{self._brand} mail bounces and complaints"
        )
        mail_events.add_to_resource_policy(
            iam.PolicyStatement(
                principals=[iam.ServicePrincipal("ses.amazonaws.com")],
                actions=["sns:Publish"],
                resources=[mail_events.topic_arn],
                conditions={"StringEquals": {"AWS:SourceAccount": self.account}},
            )
        )
        # Bounces and complaints: the address gets no more sign-in mail, and Alex an
        # alert (aws_lambda.mail_events).
        pkg = "corvo" if self._env_prefix == "CORVO_" else "comenius"
        on_mail = lambda_.DockerImageFunction(
            self,
            "MailEventsHandler",
            code=lambda_.DockerImageCode.from_image_asset(
                **image, cmd=[f"{pkg}.aws_lambda.mail_events"]
            ),
            architecture=lambda_.Architecture.ARM_64,
            memory_size=256,
            timeout=Duration.seconds(30),
            environment={
                **env,
                self._env_prefix + "ACCOUNTS_TABLE": self._accounts.table_name,
            },
            log_group=self._logs("MailEventsHandler"),
            description=f"{pkg}: suppress addresses that bounce or complain",
        )
        self._accounts.grant_read_write_data(on_mail)
        alerts.grant_publish(on_mail)
        mail_events.add_subscription(subs.LambdaSubscription(on_mail))
        config_set = ses.ConfigurationSet(
            self,
            "Mail",
            configuration_set_name=f"{self.stack_name}-Mail",
            reputation_metrics=True,
            sending_enabled=True,
            suppression_reasons=ses.SuppressionReasons.BOUNCES_AND_COMPLAINTS,
        )
        config_set.add_event_destination(
            "BouncesAndComplaints",
            destination=ses.EventDestination.sns_topic(mail_events),
            events=[
                ses.EmailSendingEvent.BOUNCE,
                ses.EmailSendingEvent.COMPLAINT,
                ses.EmailSendingEvent.REJECT,
                ses.EmailSendingEvent.RENDERING_FAILURE,
            ],
        )
        ses.EmailIdentity(
            self,
            "MailDomain",
            identity=ses.Identity.public_hosted_zone(zone),
            mail_from_domain=f"mail.{site.domain}",
            configuration_set=config_set,
        )
        # Only for the SES sandbox, which sends only to verified addresses (each gets a
        # link to click). Empty since production access (2026-11).
        for i, addr in enumerate(site.mail_test_recipients):
            ses.EmailIdentity(self, f"MailTestRecipient{i}", identity=ses.Identity.email(addr))
        route53.TxtRecord(
            self,
            "Spf",
            zone=zone,
            values=["v=spf1 include:amazonses.com ~all"],
            comment="Nothing sends with the apex as its envelope; SES uses mail.<domain>",
        )
        dmarc = "v=DMARC1; p=none; fo=1"
        if site.dmarc_rua:
            dmarc += f"; rua=mailto:{site.dmarc_rua}"
        route53.TxtRecord(self, "Dmarc", zone=zone, record_name="_dmarc", values=[dmarc])
        for fn in functions:
            fn.add_environment(
                self._env_prefix + "MAIL_CONFIGURATION_SET", config_set.configuration_set_name
            )

        CfnOutput(self, "DistributionId", value=dist.distribution_id)
        CfnOutput(self, "DistributionDomain", value=dist.distribution_domain_name)
        CfnOutput(self, "MailFrom", value=site.mail_from)
        CfnOutput(self, "MailConfigurationSet", value=config_set.configuration_set_name)
        CfnOutput(self, "MailEventsTopic", value=mail_events.topic_arn)

    def _logs(self, name: str) -> logs.LogGroup:
        return logs.LogGroup(
            self,
            f"{name}Logs",
            retention=logs.RetentionDays.THREE_MONTHS,
            removal_policy=RemovalPolicy.DESTROY,
        )
