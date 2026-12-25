"""Spec m7-ui-deploy G9: what the deployment files promise, without an AWS account."""

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from cfnlint.api import ManualArgs, lint

from evidence_warden.api import live

INFRA = Path(__file__).resolve().parents[2] / "infra"
SECRET_WORDS = re.compile(r"key|password|secret|token|database", re.IGNORECASE)


class Loader(yaml.SafeLoader):
    """YAML with CloudFormation's short tags: `!Ref X` becomes `{"Ref": "X"}`."""


def _tag(loader: Loader, suffix: str, node: yaml.Node) -> dict[str, Any]:
    if isinstance(node, yaml.ScalarNode):
        return {suffix: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {suffix: loader.construct_sequence(node, deep=True)}
    assert isinstance(node, yaml.MappingNode)
    return {suffix: loader.construct_mapping(node, deep=True)}


Loader.add_multi_constructor("!", _tag)


def load(name: str) -> dict[str, Any]:
    data = yaml.load((INFRA / name).read_text("utf-8"), Loader)  # noqa: S506 (a SafeLoader)
    assert isinstance(data, dict)
    return data


@pytest.fixture(scope="module")
def site() -> dict[str, Any]:
    return load("template.yaml")


def of(template: dict[str, Any], name: str) -> dict[str, Any]:
    properties = template["Resources"][name]["Properties"]
    assert isinstance(properties, dict)
    return properties


@pytest.mark.parametrize("name", ["template.yaml", "bootstrap.yaml"])
def test_the_templates_are_valid(name: str) -> None:
    text = (INFRA / name).read_text("utf-8")
    config = ManualArgs(regions=["eu-central-1"])
    assert lint(text, config=config) == []
    assert lint(text.replace("Properties:", "Propertys:", 1), config=config)
    # CloudFormation reads YAML without aliases, which cfn-lint accepts.
    assert not re.search(r"[:\s-][&*][a-z]\w*\s", text)


def test_the_api_streams_and_holds_no_secret_in_its_settings(site: dict[str, Any]) -> None:
    api = of(site, "Api")
    assert api["FunctionUrlConfig"] == {"AuthType": "NONE", "InvokeMode": "RESPONSE_STREAM"}
    assert api["Role"]["Sub"].endswith(":role/evidence-warden-api")
    variables = api["Environment"]["Variables"]
    assert not [name for name in variables if SECRET_WORDS.search(name)]
    assert variables["SSM_PREFIX"] == "/evidence-warden/"
    # The same image again would change nothing, and a new key would never be read.
    assert variables["RELEASE"] == {"Ref": "Release"}
    assert "Default" not in site["Parameters"]["Release"]
    assert '"Release=$tag"' in (INFRA / "deploy.sh").read_text("utf-8")
    assert of(site, "ApiLogs")["RetentionInDays"] == 14
    for name in ("OriginKey", "AlarmEmail"):
        parameter = site["Parameters"][name]
        assert parameter["NoEcho"] is True
        assert "Default" not in parameter


def test_only_cloudfront_reads_the_bucket(site: dict[str, Any]) -> None:
    bucket = of(site, "Site")
    assert set(bucket["PublicAccessBlockConfiguration"].values()) == {True}
    [statement] = of(site, "SitePolicy")["PolicyDocument"]["Statement"]
    assert statement["Principal"] == {"Service": "cloudfront.amazonaws.com"}
    assert statement["Action"] == "s3:GetObject"
    assert "distribution/${Cdn}" in str(statement["Condition"]["StringEquals"]["AWS:SourceArn"])


def test_cloudfront_adds_the_key_and_tells_the_visitors_address(site: dict[str, Any]) -> None:
    cdn = of(site, "Cdn")["DistributionConfig"]
    assert "Logging" not in cdn  # a log would hold the questions
    api = next(o for o in cdn["Origins"] if o["Id"] == "api")
    [header] = api["OriginCustomHeaders"]
    assert header["HeaderName"].lower() == live.ORIGIN_HEADER
    assert header["HeaderValue"] == {"Ref": "OriginKey"}
    # Longer than the 15 s between two signs of life of the event stream.
    assert api["CustomOriginConfig"]["OriginReadTimeout"] > 15

    config = of(site, "ApiRequest")["OriginRequestPolicyConfig"]
    forwarded = {name.lower() for name in config["HeadersConfig"]["Headers"]}
    assert config["HeadersConfig"]["HeaderBehavior"] == "whitelist"
    assert len(forwarded) <= 10  # CloudFront's limit
    assert {live.VIEWER_HEADER, "origin", "accept", "content-type"} <= forwarded
    assert not forwarded & {"host", "cookie", "authorization", live.ORIGIN_HEADER}

    paths = {b["PathPattern"]: b for b in cdn["CacheBehaviors"]}
    assert set(paths) == {"/api/*", "/mcp"}
    for behavior in paths.values():
        assert behavior["TargetOriginId"] == "api"
        assert behavior["CachePolicyId"] == "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"  # disabled
        assert behavior["Compress"] is False
        assert behavior["ViewerProtocolPolicy"] == "https-only"


def test_the_page_may_load_and_call_only_its_own_site(site: dict[str, Any]) -> None:
    headers = of(site, "Headers")["ResponseHeadersPolicyConfig"]["SecurityHeadersConfig"]
    text = headers["ContentSecurityPolicy"]["ContentSecurityPolicy"]
    policy = dict(part.split(maxsplit=1) for part in text.split(";"))
    assert policy["default-src"] == "'none'"
    assert policy["frame-ancestors"] == "'none'"
    assert set(policy.values()) == {"'none'", "'self'"}
    cdn = of(site, "Cdn")["DistributionConfig"]
    for behavior in [cdn["DefaultCacheBehavior"], *cdn["CacheBehaviors"]]:
        assert behavior["ResponseHeadersPolicyId"] == {"Ref": "Headers"}


def test_the_budget_warns_at_half_and_counts_what_credits_hide(site: dict[str, Any]) -> None:
    budget = of(site, "Budget")
    assert budget["Budget"]["CostTypes"]["IncludeCredit"] is False
    alarms = {
        (n["Notification"]["NotificationType"], n["Notification"]["Threshold"])
        for n in budget["NotificationsWithSubscribers"]
    }
    assert alarms == {("ACTUAL", 50), ("ACTUAL", 100), ("FORECASTED", 100)}
    for one in budget["NotificationsWithSubscribers"]:
        assert one["Subscribers"][0]["Address"] == {"Ref": "AlarmEmail"}


def test_the_roles_reach_only_what_they_need() -> None:
    template = load("bootstrap.yaml")
    api, deploy = of(template, "ApiRole"), of(template, "DeployRole")

    def statements(role: dict[str, Any]) -> list[dict[str, Any]]:
        found = role["Policies"][0]["PolicyDocument"]["Statement"]
        assert isinstance(found, list)
        return found

    def parameters(role: dict[str, Any]) -> set[str]:
        return set(re.findall(r"parameter/evidence-warden/(\w+)", json.dumps(statements(role))))

    # The API reads exactly the secrets that it loads at its start.
    assert parameters(api) == set(live.SECRETS)
    assert parameters(deploy) == {"DATABASE_URL", "ORIGIN_KEY", "ALARM_EMAIL"}
    actions = [a for s in statements(deploy) for a in _list(s["Action"])]
    assert {a for a in actions if a.startswith("iam:")} == {"iam:GetRole", "iam:PassRole"}
    assert "*" not in actions
    trust = deploy["AssumeRolePolicyDocument"]["Statement"][0]["Condition"]
    assert list(trust) == ["StringEquals"]  # no wildcards
    subject = trust["StringEquals"]["token.actions.githubusercontent.com:sub"]
    assert subject == {"Sub": "repo:${GitHubRepository}:environment:production"}
    # GitHub puts both ids into the tokens of repositories made since July 2026.
    repository = template["Parameters"]["GitHubRepository"]["Default"]
    assert re.fullmatch(r"[\w-]+@\d+/[\w-]+@\d+", repository)


def _list(value: str | list[str]) -> list[str]:
    return [value] if isinstance(value, str) else value


def test_the_image_starts_the_live_api_the_way_the_adapter_expects() -> None:
    text = (INFRA / "Dockerfile").read_text("utf-8")
    assert 'CMD ["python", "-m", "evidence_warden.api.live"]' in text
    env = dict(re.findall(r"(\w+)=(\S+)", text[text.index("ENV PATH=/app") :]))
    assert env["AWS_LWA_PORT"] == str(live.PORT)
    assert env["AWS_LWA_READINESS_CHECK_PATH"] == live.HEALTH
    assert (env["AWS_LWA_INVOKE_MODE"], env["AWS_LWA_ASYNC_INIT"]) == ("response_stream", "true")
    assert env["MODEL_MODE"] == "sdk"


def test_the_workflow_signs_in_without_a_stored_key() -> None:
    path = INFRA.parent / ".github" / "workflows" / "deploy.yml"
    text = path.read_text("utf-8")
    workflow = yaml.safe_load(text)
    assert workflow["permissions"] == {"contents": "read", "id-token": "write"}
    assert workflow["jobs"]["deploy"]["environment"] == "production"
    assert list(workflow[True]) == ["workflow_dispatch"]  # YAML reads the key `on` as true
    assert "secrets." not in text
    assert "aws-access-key-id" not in text
