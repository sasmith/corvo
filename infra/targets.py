"""Deployment targets: the AWS account the CDK app and the scripts in infra/ act on.

infra/targets.local.json (gitignored: account ids, profile names and addresses never go
into this public repo) has one entry per account; infra/targets.example.json is its
template, and CORVO_TARGETS_FILE points elsewhere. `cdk` takes `-c target=NAME`; the
scripts take the target as their first argument; both fall back to the file's `default`.
Every account-specific name (stack, bucket, secret, policies, roles, bootstrap qualifier)
derives from the target's `account`, `region` and `name`, so nothing else in the repo
hard-codes an account id.

Standard library only: infra/iam/setup.sh runs it with the system python3.

    python3 infra/targets.py env [TARGET]             # shell assignments, for eval
    python3 infra/targets.py render-iam [TARGET] DIR  # IAM policy JSON from iam/templates
    python3 infra/targets.py render-budget [TARGET] DIR
    python3 infra/targets.py feed-statement [TARGET] # bucket policy statement(s), see setup.sh
"""

from __future__ import annotations

import json
import os
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from string import Template

HERE = Path(__file__).resolve().parent
TARGETS_FILE = HERE / "targets.local.json"  # gitignored; never commit it
EXAMPLE_FILE = HERE / "targets.example.json"
TEMPLATES = HERE / "iam" / "templates"
EDGE_REGION = "us-east-1"  # CloudFront takes its certificates from this region only
IAM_TEMPLATES = (
    "boundary-policy",
    "cfn-execution-policy",
    "cfn-execution-site-policy",  # the public site's part (CloudFront, ACM, Route 53, SES)
    "deployer-policy",
    "operator-policy",
)


@dataclass(frozen=True)
class Target:
    key: str
    account: str
    region: str
    name: str  # the stack id; the stack's resources are named <name>-*
    legacy_names: bool = False  # deployed before the rename: old handler/env/text names
    extra_feeds: tuple[str, ...] = ()
    admin_profile: str = ""
    source_profile: str = ""
    trusted_user: str | None = None  # an IAM user in the account, or ...
    trusted_sso_permission_set: str | None = None  # ... an IAM Identity Center permission set
    operator_user: str | None = None  # IAM user given the operator policy (else a role)
    # The public site (docs/DOMAIN.md): {"name": "heycorvo.com", "zone_id": "Z…",
    # "certificate_arn": "arn:aws:acm:us-east-1:…", "dmarc_rua": "you@example.com"}.
    # zone_id comes with the domain's registration; certificate_arn is the output of the
    # <Name>Cert stack (us-east-1), which deploys first.
    domain: dict | None = None
    # The stack still has the old Cognito sign-in pool (pre-removal code). Only then does
    # the CloudFormation execution policy keep its SignInUserPool* statements, which it
    # needs to update or delete the pool.
    user_pool: bool = False
    # The courses the Lambda image bundles (courses/<name>/course.toml in the checkout,
    # gitignored). Set, the CDK app refuses to synth when the checkout's set differs
    # (check_bundle), so a fresh worktree or a stray folder can't change it unnoticed.
    bundled_courses: tuple[str, ...] | None = None
    # Subscribed to the stack's failure / needs-review alerts (cdk -c alert_email=...
    # overrides it), and infra/budget.sh's default for the budget alerts.
    alert_email: str | None = None
    # [accounts] admin_email for the Lambdas (owns courses with no recorded owner, gets
    # spending-cap and feedback mail): the image's CORVO_ADMIN_EMAIL, a build argument.
    admin_email: str | None = None

    # Derived names --------------------------------------------------------------------
    @property
    def slug(self) -> str:
        return self.name.lower()

    @property
    def qualifier(self) -> str:  # CDK bootstrap qualifier
        return self.slug

    @property
    def toolkit_stack(self) -> str:
        return f"CDKToolkit-{self.slug}"

    @property
    def data_bucket(self) -> str:
        return f"{self.slug}-data-{self.account}-{self.region}"

    @property
    def secret_name(self) -> str:
        return f"{self.slug}/api-keys"

    @property
    def boundary_policy(self) -> str:
        return f"{self.name}Boundary"

    @property
    def deploy_profile(self) -> str:
        return f"{self.slug}-deploy"

    @property
    def deployer_role(self) -> str:
        return f"{self.slug}-deployer"

    @property
    def operator_role(self) -> str | None:
        """A role with the operator policy, when there's no IAM user to attach it to."""
        return None if self.operator_user else f"{self.slug}-operator"

    @property
    def operator_profile(self) -> str:
        return self.operator_role or self.source_profile

    @property
    def domain_name(self) -> str:
        return (self.domain or {}).get("name", "")

    @property
    def zone_id(self) -> str:
        return (self.domain or {}).get("zone_id") or ""

    @property
    def certificate_arn(self) -> str:
        return (self.domain or {}).get("certificate_arn") or ""

    @property
    def cert_stack(self) -> str:
        return f"{self.name}Cert"

    @property
    def feed_buckets(self) -> list[str]:
        return sorted({f.strip("/").split("/", 1)[0] for f in self.extra_feeds})

    def env(self) -> dict[str, str]:
        """What the shell scripts need, as NAME=value."""
        return {
            "TARGET": self.key,
            "ACCOUNT": self.account,
            "REGION": self.region,
            "NAME": self.name,
            "SLUG": self.slug,
            "QUALIFIER": self.qualifier,
            "TOOLKIT_STACK": self.toolkit_stack,
            "DATA_BUCKET": self.data_bucket,
            "SECRET_NAME": self.secret_name,
            "ADMIN_PROFILE": self.admin_profile,
            "SOURCE_PROFILE": self.source_profile,
            "DEPLOY_PROFILE": self.deploy_profile,
            "DEPLOYER_ROLE": self.deployer_role,
            "OPERATOR_USER": self.operator_user or "",
            "OPERATOR_ROLE": self.operator_role or "",
            "OPERATOR_PROFILE": self.operator_profile,
            "DOMAIN": self.domain_name,
            "EDGE_REGION": EDGE_REGION if self.domain_name else "",
            "CERT_STACK": self.cert_stack if self.domain_name else "",
            "ALERT_EMAIL": self.alert_email or "",
        }

    # IAM documents ---------------------------------------------------------------------
    def _subst(self) -> dict[str, str]:
        return {
            "ACCOUNT": self.account,
            "REGION": self.region,
            "NAME": self.name,
            "SLUG": self.slug,
            "EDGE_REGION": EDGE_REGION,
            # Without a domain, the site statements name one that can't exist.
            "DOMAIN": self.domain_name or "no-domain.invalid",
            # The hosted zone Route 53 made at registration; until then any zone (the
            # record-name condition still limits changes to the domain).
            "ZONE_ID": self.zone_id or "*",
        }

    def mail_identity_arns(self) -> list[str]:
        """SES identities the stack manages: the domain and any sandbox test recipients."""
        names = [self.domain_name, *((self.domain or {}).get("mail_test_recipients") or ())]
        return [f"arn:aws:ses:{self.region}:{self.account}:identity/{n}" for n in names if n]

    def iam_policy(self, template: str) -> dict:
        text = Template((TEMPLATES / f"{template}.json").read_text()).substitute(self._subst())
        doc = json.loads(text)
        if not self.domain_name:  # the public site's statements (Sid Site*) need a domain
            doc["Statement"] = [
                s for s in doc["Statement"] if not s.get("Sid", "").startswith("Site")
            ]
        if not self.user_pool:  # the old Cognito sign-in (docs/ACCOUNTS.md)
            doc["Statement"] = [
                s for s in doc["Statement"] if not s.get("Sid", "").startswith("SignInUserPool")
            ]
        buckets = [self.data_bucket, *self.feed_buckets]
        arns = [a for b in buckets for a in (f"arn:aws:s3:::{b}", f"arn:aws:s3:::{b}/*")]
        for stmt in doc["Statement"]:
            if stmt.get("Resource") == "@BUCKET_ARNS":
                stmt["Resource"] = arns
            elif "@MAIL_IDENTITY_ARNS" in (stmt.get("Resource") or []):
                i = stmt["Resource"].index("@MAIL_IDENTITY_ARNS")
                stmt["Resource"][i : i + 1] = self.mail_identity_arns()
        return doc

    def trust_policy(self) -> dict:
        """Who may assume the deployer (and operator) role: Alex's IAM user or his SSO role."""
        actions = ["sts:AssumeRole", "sts:TagSession"]
        if self.trusted_user:
            stmt = {
                "Effect": "Allow",
                "Principal": {"AWS": f"arn:aws:iam::{self.account}:user/{self.trusted_user}"},
                "Action": actions,
            }
        elif self.trusted_sso_permission_set:
            # Identity Center roles have generated names; match them by permission set.
            sso = (
                f"arn:aws:iam::{self.account}:role/aws-reserved/sso.amazonaws.com/"
                f"*AWSReservedSSO_{self.trusted_sso_permission_set}_*"
            )
            stmt = {
                "Effect": "Allow",
                "Principal": {"AWS": f"arn:aws:iam::{self.account}:root"},
                "Action": actions,
                "Condition": {"ArnLike": {"aws:PrincipalArn": sso}},
            }
        else:
            raise SystemExit(f"target {self.key}: set trusted_user or trusted_sso_permission_set")
        return {"Version": "2012-10-17", "Statement": [stmt]}

    def render_iam(self, out: Path) -> list[Path]:
        out.mkdir(parents=True, exist_ok=True)
        docs = {t: self.iam_policy(t) for t in IAM_TEMPLATES}
        docs["deployer-trust"] = self.trust_policy()
        paths = []
        for name, doc in docs.items():
            path = out / f"{name}.json"
            path.write_text(json.dumps(doc, indent=2) + "\n")
            paths.append(path)
        return paths

    # Budget (infra/budget.sh) ----------------------------------------------------------
    @property
    def budget_stop_policy(self) -> str:
        return f"{self.name}BudgetStop"

    @property
    def budget_actions_role(self) -> str:
        return f"{self.slug}-budget-actions"

    def render_budget(self, out: Path) -> list[Path]:
        out.mkdir(parents=True, exist_ok=True)
        stop_arn = f"arn:aws:iam::{self.account}:policy/{self.budget_stop_policy}"
        docs = {
            # Attached to every role of the stack when the budget's action fires: no
            # scheduled dispatch, no lesson queueing, no Polly.
            "budget-stop-policy": {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Sid": "BudgetExceeded",
                        "Effect": "Deny",
                        "Action": [
                            "lambda:InvokeFunction",
                            "polly:SynthesizeSpeech",
                            "sqs:SendMessage",
                        ],
                        "Resource": "*",
                    }
                ],
            },
            "budget-actions-trust": {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Principal": {"Service": "budgets.amazonaws.com"},
                        "Action": "sts:AssumeRole",
                        "Condition": {"StringEquals": {"aws:SourceAccount": self.account}},
                    }
                ],
            },
            # The action's role may attach and detach the stop policy, nothing else.
            "budget-actions-policy": {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Sid": "AttachStopPolicyToStackRoles",
                        "Effect": "Allow",
                        "Action": ["iam:AttachRolePolicy", "iam:DetachRolePolicy"],
                        "Resource": f"arn:aws:iam::{self.account}:role/{self.name}-*",
                        "Condition": {"ArnEquals": {"iam:PolicyARN": stop_arn}},
                    }
                ],
            },
        }
        paths = []
        for name, doc in docs.items():
            path = out / f"{name}.json"
            path.write_text(json.dumps(doc, indent=2) + "\n")
            paths.append(path)
        return paths

    # Cross-account feed ----------------------------------------------------------------
    def feed_statements(self) -> dict[str, dict]:
        """Bucket policy statements for feeds in another account (bucket -> statement):
        this account's worker role may write and read under the feed prefix. The owning
        account adds them to the bucket's policy (infra/iam/feed-access.sh)."""
        out = {}
        worker_role = f"arn:aws:iam::{self.account}:role/{self.name}-WorkerServiceRole*"
        for feed in self.extra_feeds:
            bucket, _, prefix = feed.strip("/").partition("/")
            out[bucket] = {
                "Sid": f"{self.name}WorkerWritesFeed{self.account}",
                "Effect": "Allow",
                "Principal": {"AWS": f"arn:aws:iam::{self.account}:root"},
                "Action": ["s3:PutObject", "s3:GetObject"],
                "Resource": f"arn:aws:s3:::{bucket}/{prefix + '/' if prefix else ''}*",
                "Condition": {"ArnLike": {"aws:PrincipalArn": worker_role}},
            }
        return out


def load(key: str | None = None, path: Path | None = None) -> Target:
    path = path or Path(os.environ.get("CORVO_TARGETS_FILE") or TARGETS_FILE)
    if not path.exists():
        raise SystemExit(
            f"no {path}: copy {EXAMPLE_FILE.name} there and fill in the real accounts "
            "(it is gitignored; never commit it), or set CORVO_TARGETS_FILE"
        )
    data = json.loads(path.read_text())
    key = key or str(data["default"])
    try:
        raw = dict(data["targets"][key])
    except KeyError:
        have = ", ".join(data["targets"])
        raise SystemExit(f"no target {key!r} in {path} (have: {have})") from None
    if not raw.get("account"):
        raise SystemExit(f"target {key!r}: set its 12-digit account id in {path}")
    raw = {k: v for k, v in raw.items() if not k.startswith("_")}
    raw["extra_feeds"] = tuple(raw.get("extra_feeds") or ())
    if raw.get("bundled_courses") is not None:
        raw["bundled_courses"] = tuple(raw["bundled_courses"])
    return Target(key=key, **raw)


# The first line corvo writes into its local copy of an app-made course's course.toml
# (corvo.config._FETCHED). Storage is the source of truth for those, so infra/Dockerfile
# drops them from the image.
FETCHED_MARK = "# corvo: fetched from "


def bundled_courses(repo: Path) -> list[str]:
    """The courses an image built from this checkout bundles: courses/*/course.toml,
    less corvo's local copies of app-made courses."""
    out = []
    for path in sorted((repo / "courses").glob("*/course.toml")):
        with path.open(encoding="utf-8", errors="replace") as f:
            if not f.readline().startswith(FETCHED_MARK):
                out.append(path.parent.name)
    return out


def check_bundle(target: Target, repo: Path) -> list[str]:
    """The bundled courses; SystemExit if the target lists others (bundled_courses)."""
    have = bundled_courses(repo)
    if target.bundled_courses is None:
        return have
    want = set(target.bundled_courses)
    missing, extra = sorted(want - set(have)), sorted(set(have) - want)
    problems = [
        f"courses/{n}/course.toml is missing (courses/ is gitignored: deploy from the "
        "checkout that has it, not a fresh worktree)"
        for n in missing
    ] + [
        f"courses/{n}/course.toml would be bundled but the targets file doesn't list it "
        "(move the folder out of courses/, or add it to bundled_courses)"
        for n in extra
    ]
    if problems:
        raise SystemExit(
            f"target {target.key!r}: the image would bundle {have}, not "
            f"bundled_courses {sorted(want)}:\n  " + "\n  ".join(problems)
        )
    return have


def main(argv: list[str]) -> None:
    if not argv:
        raise SystemExit(__doc__)
    cmd, args = argv[0], argv[1:]
    if cmd == "env":
        target = load(args[0] if args else None)
        for k, v in target.env().items():
            print(f"{k}={shlex.quote(v)}")
    elif cmd in ("render-iam", "render-budget"):
        if not args:
            raise SystemExit(f"usage: {cmd} [TARGET] DIR")
        target = load(args[0] if len(args) > 1 else None)
        render = target.render_iam if cmd == "render-iam" else target.render_budget
        for p in render(Path(args[-1])):
            print(p)
    elif cmd == "feed-statement":
        print(json.dumps(load(args[0] if args else None).feed_statements(), indent=2))
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
