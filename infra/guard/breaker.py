"""The circuit breaker (docs/DEPLOY.md): stops Corvo when it spends too fast.

Every 5 minutes it adds up a few CloudWatch metrics over the last hour and day. Over a limit
(or when the AWS budget reaches 100%, through SNS) it trips: every function gets zero
concurrency and every role of the stack a deny-everything policy. It stays tripped until
`infra/guard.py reset`. infra/guard.py puts this file inline in the admin-run
<slug>-limits stack, so it imports nothing but boto3, and no deploy of Corvo can change it.
"""

import json
import os
from datetime import UTC, datetime, timedelta

import boto3

PERIOD = 300


def recent_sums(limit, start, now):
    """(last hour, last day) of one metric, in the limit's unit."""
    cw = boto3.client("cloudwatch", region_name=limit["region"])
    stat = {
        "Metric": {
            "Namespace": limit["namespace"],
            "MetricName": limit["metric"],
            "Dimensions": [{"Name": k, "Value": v} for k, v in limit["dimensions"].items()],
        },
        "Period": PERIOD,
        "Stat": "Sum",
    }
    hour = day = 0.0
    query = [{"Id": "m", "MetricStat": stat}]
    pages = cw.get_paginator("get_metric_data").paginate(
        MetricDataQueries=query, StartTime=start, EndTime=now
    )
    for page in pages:
        for result in page["MetricDataResults"]:
            for at, value in zip(result["Timestamps"], result["Values"], strict=True):
                day += value
                if at >= now - timedelta(seconds=3600 + PERIOD):
                    hour += value
    return hour * limit["scale"], day * limit["scale"]


def over_limits(now):
    """What is over its limit, in words. Spending before the last reset doesn't count."""
    ssm = boto3.client("ssm")
    since = ssm.get_parameter(Name=os.environ["SINCE_PARAM"])["Parameter"]["Value"]
    # The bucket the reset fell in still holds what tripped it, so start at the next one.
    reset = datetime.fromtimestamp((int(since) // PERIOD + 1) * PERIOD, UTC)
    start = max(now - timedelta(days=1), reset)
    if start >= now:
        return []
    out = []
    for limit in json.loads(os.environ["LIMITS"]):
        hour, day = recent_sums(limit, start, now)
        for window, value in (("hour", hour), ("day", day)):
            if value > limit[window]:
                most = f"{limit[window]:,} a{'n' if window == 'hour' else ''} {window}"
                out.append(f"{limit['name']}: {value:,.1f} in the last {window} (limit {most})")
    return out


def trip(reasons):
    """Stop everything. Safe to repeat: mails only when a function was still running."""
    lam, iam = boto3.client("lambda"), boto3.client("iam")
    prefix, policy = os.environ["PREFIX"], os.environ["STOP_POLICY_ARN"]
    stopped, errors = [], []
    for page in lam.get_paginator("list_functions").paginate():
        for name in (f["FunctionName"] for f in page["Functions"]):
            if not name.startswith(prefix):
                continue
            try:
                now = lam.get_function_concurrency(FunctionName=name)
                lam.put_function_concurrency(FunctionName=name, ReservedConcurrentExecutions=0)
                if now.get("ReservedConcurrentExecutions") != 0:
                    stopped.append(name)
            except Exception as e:  # stop the rest anyway
                errors.append(f"{name}: {e}")
    for page in iam.get_paginator("list_roles").paginate():
        for name in (r["RoleName"] for r in page["Roles"]):
            if not name.startswith(prefix):
                continue
            try:
                iam.attach_role_policy(RoleName=name, PolicyArn=policy)
            except Exception as e:
                errors.append(f"{name}: {e}")
    if stopped or errors:
        lines = ["Corvo was stopped by its circuit breaker.", "", *reasons, ""]
        lines += [f"Stopped {len(stopped)} functions. The site is down; podcast feeds still work."]
        lines += [f"COULD NOT STOP {e}" for e in errors]
        lines += ["", "To start it again: docs/DEPLOY.md, 'When the breaker trips'."]
        boto3.client("sns").publish(
            TopicArn=os.environ["ALERTS_TOPIC"],
            Subject="Corvo stopped: spending limit",
            Message="\n".join(lines),
        )
    if errors:
        raise RuntimeError("; ".join(errors))  # the breaker's own alarm


def handler(event, context):
    if event.get("Records"):  # only the AWS budget may publish to the trip topic
        reasons = ["The AWS budget reached 100%."]
    elif event.get("trip"):
        reasons = [f"Tripped by hand: {event['trip']}"]
    else:
        reasons = over_limits(datetime.now(UTC))
    if reasons:
        trip(reasons)
    return {"tripped": bool(reasons), "reasons": reasons}
