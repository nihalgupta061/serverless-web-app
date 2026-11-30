"""Static checks on the SAM template. None of these deploys anything."""

import pathlib

import pytest
from cfnlint.api import lint_file
from cfnlint.decode import cfn_yaml

TEMPLATE_PATH = pathlib.Path(__file__).resolve().parents[1] / "template.yaml"


@pytest.fixture(scope="module")
def template():
    return cfn_yaml.load(str(TEMPLATE_PATH))


def test_cfn_lint_reports_nothing():
    findings = [f"{match.rule.id} line {match.linenumber}: {match.message}" for match in lint_file(TEMPLATE_PATH)]

    assert findings == []


def test_optional_or_required_mfa_names_a_method(template):
    pool = template["Resources"]["UserPool"]["Properties"]

    if pool.get("MfaConfiguration", "OFF") != "OFF":
        assert pool.get("EnabledMfas"), "Cognito needs at least one MFA method when MFA is not OFF"


def test_failed_first_deployment_does_not_orphan_the_named_table(template):
    assert template["Resources"]["ItemsTable"]["DeletionPolicy"] == "RetainExceptOnCreate"


def test_user_pool_protection_is_on_by_default_and_can_be_changed(template):
    value = template["Resources"]["UserPool"]["Properties"]["DeletionProtection"]

    assert value == {"Ref": "UserPoolDeletionProtection"}
    assert template["Parameters"]["UserPoolDeletionProtection"]["Default"] == "ACTIVE"


def test_every_api_route_requires_sign_in(template):
    resources = template["Resources"]
    routes = resources["ItemsFunction"]["Properties"]["Events"].values()

    assert resources["ServerlessApi"]["Properties"]["Auth"]["DefaultAuthorizer"] == "CognitoJwtAuthorizer"
    assert len(routes) == 5
    assert not [route for route in routes if "Auth" in route["Properties"]]


def test_function_can_only_read_and_write_its_own_table(template):
    [policy] = template["Resources"]["ItemsFunction"]["Properties"]["Policies"]
    [statement] = policy["Statement"]

    assert statement["Resource"] == {"Fn::GetAtt": ["ItemsTable", "Arn"]}
    assert sorted(statement["Action"]) == [
        f"dynamodb:{name}" for name in ("DeleteItem", "GetItem", "PutItem", "Query", "UpdateItem")
    ]
