"""CDK stack for scheduled lessons (docs/MULTIUSER.md, "Lambda constraints").

EventBridge Scheduler (daily) → dispatcher Lambda → SQS FIFO (group = course) →
worker Lambda (container image), one lesson per message. State, outputs, and the
TTS cache live under s3://<bucket>/data/; public feeds under s3://<bucket>/feeds/.
"""

from __future__ import annotations

from pathlib import Path

from aws_cdk import (
    CfnOutput,
    Duration,
    IgnoreMode,
    RemovalPolicy,
    Size,
    Stack,
)
from aws_cdk import aws_cloudwatch as cw
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_cognito as cognito
from aws_cdk import aws_ecr_assets as ecr_assets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_lambda_event_sources as sources
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_scheduler as scheduler
from aws_cdk import aws_secretsmanager as sm
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subs
from aws_cdk import aws_sqs as sqs
from constructs import Construct

REPO = Path(__file__).resolve().parent.parent
WORKER_TIMEOUT = Duration.minutes(15)  # Lambda's maximum; a lesson takes ~3 min

# Cognito "custom message" trigger: the forgot-password code is the page's sign-in code.
SIGN_IN_EMAIL = """
def handler(event, context):
    if event["triggerSource"] == "CustomMessage_ForgotPassword":
        code = event["request"]["codeParameter"]
        event["response"]["emailSubject"] = "Your BRAND sign-in code"
        event["response"]["emailMessage"] = (
            f"Your sign-in code for your BRAND lessons is <b>{code}</b>.<br><br>"
            "It works for one hour. If you didn't ask for it, you can ignore this email."
        )
    return event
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
        extra_feeds: list[str] | None = None,
        operators: list[str] | None = None,
        schedule: str = "cron(0 6 * * ? *)",
        timezone: str = "America/Los_Angeles",
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)
        # Corvo was called Comenius. A stack deployed before the rename (legacy_names)
        # keeps the old handler module (comenius.aws_lambda.*, via the comenius alias
        # package), COMENIUS_* env vars, descriptions and sign-in email until it is torn
        # down, so its updates stay image-only.
        pkg, env_prefix, brand = (
            ("comenius", "COMENIUS_", "Comenius") if legacy_names else ("corvo", "CORVO_", "Corvo")
        )
        self._brand = brand

        def env_vars(**values: str) -> dict[str, str]:
            return {env_prefix + k: v for k, v in values.items()}

        # Bucket name is fixed so course.toml files can name it.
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
                block_public_policy=False,
                restrict_public_buckets=False,
            ),
            removal_policy=RemovalPolicy.RETAIN,
            # The lesson page keeps flashcard clips (feeds/*/media/) for offline review,
            # which needs it to read them: anonymous GETs from any origin, like the feed.
            cors=[
                s3.CorsRule(
                    allowed_methods=[s3.HttpMethods.GET, s3.HttpMethods.HEAD],
                    allowed_origins=["*"],
                    allowed_headers=["*"],
                    exposed_headers=["Content-Length", "Content-Range", "ETag"],
                    max_age=86400,
                )
            ],
        )
        # Podcast apps fetch feed.xml and episodes anonymously. The random per-course
        # prefix is the only secret, and listing the bucket is not allowed.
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

        image = dict(
            directory=str(REPO),
            file="infra/Dockerfile",
            platform=ecr_assets.Platform.LINUX_ARM64,
            ignore_mode=IgnoreMode.DOCKER,  # honor .dockerignore when hashing the asset
        )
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
            environment={**env, **env_vars(SECRET_ARN=secret.secret_arn)},
            log_group=self._logs("Worker"),
            description=f"{pkg}: make one lesson for one course",
        )
        worker.add_event_source(sources.SqsEventSource(queue, batch_size=1))
        bucket.grant_read_write(worker)
        secret.grant_read(worker)
        alerts.grant_publish(worker)
        worker.add_to_role_policy(
            iam.PolicyStatement(actions=["polly:SynthesizeSpeech"], resources=["*"])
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

        pool, client = self._sign_in()

        # The learner's page and its small API (aws_lambda.api), on a function URL. Two
        # ways in: email sign-in (Cognito ID token + users/<email>.json, auth.py), or a
        # course's private link /c/<course>#t=<token> (the token in storage).
        web = lambda_.DockerImageFunction(
            self,
            "Web",
            code=lambda_.DockerImageCode.from_image_asset(**image, cmd=[f"{pkg}.aws_lambda.api"]),
            architecture=lambda_.Architecture.ARM_64,
            memory_size=512,
            timeout=Duration.seconds(20),
            environment={
                **env,
                **env_vars(
                    QUEUE_URL=queue.queue_url,
                    USER_POOL_ID=pool.user_pool_id,
                    CLIENT_ID=client.user_pool_client_id,
                ),
            },
            log_group=self._logs("Web"),
            description=f"{pkg}: lesson page and Listened marks",
        )
        bucket.grant_read_write(web)
        queue.grant_send_messages(web)
        web_url = web.add_function_url(auth_type=lambda_.FunctionUrlAuthType.NONE)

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
        CfnOutput(self, "UserPoolId", value=pool.user_pool_id)
        CfnOutput(self, "UserPoolClientId", value=client.user_pool_client_id)

    def _sign_in(self) -> tuple[cognito.UserPool, cognito.UserPoolClient]:
        """Email sign-in for the page, with Cognito's own email sender (no SES, no domain).

        Cognito only sends passwordless EMAIL_OTP codes through SES, so the page uses the
        code Cognito *can* email with its default sender: the forgot-password code. The
        page confirms it with a fresh random password and signs in with that password
        once; nobody ever knows or types a password. Lite tier (free for <10k monthly
        users); the default sender allows about 50 emails a day. Users are added only by
        `corvo cloud user add` (AdminCreateUser + a random password, so the account
        is confirmed and can receive codes).
        """
        # Word the emailed code as a sign-in code rather than a password reset.
        message = lambda_.Function(
            self,
            "SignInEmail",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="index.handler",
            code=lambda_.Code.from_inline(SIGN_IN_EMAIL.replace("BRAND", self._brand)),
            memory_size=128,
            timeout=Duration.seconds(5),
            log_group=self._logs("SignInEmail"),
            description=f"{self._brand.lower()}: wording of the emailed sign-in code",
        )
        pool = cognito.UserPool(
            self,
            "Learners",
            feature_plan=cognito.FeaturePlan.LITE,
            self_sign_up_enabled=False,
            sign_in_aliases=cognito.SignInAliases(email=True),
            sign_in_case_sensitive=False,
            auto_verify=cognito.AutoVerifiedAttrs(email=True),
            standard_attributes=cognito.StandardAttributes(
                email=cognito.StandardAttribute(required=True, mutable=True)
            ),
            account_recovery=cognito.AccountRecovery.EMAIL_ONLY,
            mfa=cognito.Mfa.OFF,
            email=cognito.UserPoolEmail.with_cognito(),
            lambda_triggers=cognito.UserPoolTriggers(custom_message=message),
            deletion_protection=False,
            removal_policy=RemovalPolicy.DESTROY,  # users are re-made with the CLI
        )
        client = pool.add_client(
            "Page",
            generate_secret=False,  # a public client: the page runs in the browser
            auth_flows=cognito.AuthFlow(user_password=True),
            disable_o_auth=True,  # no hosted UI
            prevent_user_existence_errors=True,
            enable_token_revocation=True,
            id_token_validity=Duration.hours(1),
            access_token_validity=Duration.hours(1),
            refresh_token_validity=Duration.days(30),
        )
        return pool, client

    def _logs(self, name: str) -> logs.LogGroup:
        return logs.LogGroup(
            self,
            f"{name}Logs",
            retention=logs.RetentionDays.THREE_MONTHS,
            removal_policy=RemovalPolicy.DESTROY,
        )
