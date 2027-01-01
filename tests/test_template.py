"""Static checks on the SAM template. None of these deploys anything.

Each test below the first few reads template.yaml and fails when it stops saying what the README says.
If you change a setting on purpose, change the test and the README together.
"""

import json
import pathlib
import re
from types import SimpleNamespace

import pytest
from cfnlint.api import lint_file
from cfnlint.decode import cfn_yaml
from samtranslator.translator.transform import transform

TEMPLATE_PATH = pathlib.Path(__file__).resolve().parents[1] / "template.yaml"


@pytest.fixture(scope="module")
def template():
    return cfn_yaml.load(str(TEMPLATE_PATH))


def test_cfn_lint_reports_nothing():
    findings = [f"{match.rule.id} line {match.linenumber}: {match.message}" for match in lint_file(TEMPLATE_PATH)]

    assert findings == []


def test_sam_can_expand_the_template_and_every_route_needs_an_access_token(template, monkeypatch):
    """cfn-lint accepts templates that SAM refuses to deploy, so run SAM's own transform too."""
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    document = json.loads(json.dumps(template))
    # What "sam package" does: the local source folder becomes an S3 object.
    document["Resources"]["ItemsFunction"]["Properties"]["CodeUri"] = "s3://bucket/code.zip"
    policies = {name: f"arn:aws:iam::aws:policy/{name}" for name in ("AWSLambdaBasicExecutionRole", "AWSXrayWriteOnlyAccess")}

    expanded = transform(document, {}, SimpleNamespace(load=lambda: policies))

    paths = expanded["Resources"]["ServerlessApi"]["Properties"]["Body"]["paths"]
    routes = [route for methods in paths.values() for route in methods.values()]
    assert len(routes) == 5
    assert all(route["security"] == [{"CognitoJwtAuthorizer": ["openid"]}] for route in routes)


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


def props(template, name):
    return template["Resources"][name]["Properties"]


def sub(value):
    """The text of a `!Sub`, so that tests can look for what it says."""
    return value["Fn::Sub"]


# --- the frontend: private S3 bucket behind CloudFront -----------------------------------------------


def test_frontend_bucket_is_private_encrypted_and_versioned(template):
    bucket = props(template, "FrontendBucket")

    assert bucket["PublicAccessBlockConfiguration"] == dict.fromkeys(
        ("BlockPublicAcls", "BlockPublicPolicy", "IgnorePublicAcls", "RestrictPublicBuckets"), True
    )
    assert bucket["BucketEncryption"]["ServerSideEncryptionConfiguration"][0]["ServerSideEncryptionByDefault"] == {
        "SSEAlgorithm": "AES256"
    }
    assert bucket["VersioningConfiguration"] == {"Status": "Enabled"}
    assert "WebsiteConfiguration" not in bucket and "AccessControl" not in bucket


def test_only_this_cloudfront_distribution_can_read_the_bucket_and_only_over_https(template):
    statements = {s["Sid"]: s for s in props(template, "FrontendBucketPolicy")["PolicyDocument"]["Statement"]}
    read, deny = statements["AllowCloudFrontReadOnly"], statements["DenyInsecureTransport"]

    assert set(statements) == {"AllowCloudFrontReadOnly", "DenyInsecureTransport"}
    assert read["Effect"] == "Allow" and read["Principal"] == {"Service": "cloudfront.amazonaws.com"}
    assert read["Action"] == "s3:GetObject"
    assert read["Resource"] == {"Fn::Sub": "${FrontendBucket.Arn}/*"}
    assert sub(read["Condition"]["StringEquals"]["AWS:SourceArn"]).endswith(":distribution/${FrontendDistribution}")
    assert deny["Effect"] == "Deny" and deny["Principal"] == "*" and deny["Action"] == "s3:*"
    assert deny["Resource"] == [{"Fn::GetAtt": ["FrontendBucket", "Arn"]}, {"Fn::Sub": "${FrontendBucket.Arn}/*"}]
    assert deny["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}


def test_cloudfront_reads_the_bucket_through_origin_access_control_and_redirects_to_https(template):
    config = props(template, "FrontendDistribution")["DistributionConfig"]
    [origin] = config["Origins"]
    behavior = config["DefaultCacheBehavior"]

    assert origin["OriginAccessControlId"] == {"Ref": "FrontendOriginAccessControl"}
    assert origin["S3OriginConfig"] == {"OriginAccessIdentity": ""}
    assert origin["DomainName"] == {"Fn::GetAtt": ["FrontendBucket", "RegionalDomainName"]}
    access_control = props(template, "FrontendOriginAccessControl")["OriginAccessControlConfig"]
    assert access_control["OriginAccessControlOriginType"] == "s3"
    assert (access_control["SigningBehavior"], access_control["SigningProtocol"]) == ("always", "sigv4")
    assert behavior["ViewerProtocolPolicy"] == "redirect-to-https"
    assert behavior["AllowedMethods"] == ["GET", "HEAD", "OPTIONS"]
    assert behavior["ResponseHeadersPolicyId"] == {"Ref": "FrontendSecurityHeaders"}


def test_browser_security_headers_are_set_and_cannot_be_overridden_by_the_origin(template):
    headers = props(template, "FrontendSecurityHeaders")["ResponseHeadersPolicyConfig"]["SecurityHeadersConfig"]
    text = " ".join(sub(headers["ContentSecurityPolicy"]["ContentSecurityPolicy"]).split())
    directives = {name: sources for name, *sources in (part.split() for part in text.split(";") if part.strip())}

    assert directives == {
        "default-src": ["'self'"],
        "base-uri": ["'none'"],
        "object-src": ["'none'"],
        "frame-ancestors": ["'none'"],
        "form-action": ["'self'"],
        "script-src": ["'self'"],
        "style-src": ["'self'"],
        "img-src": ["'self'", "data:"],
        "connect-src": [
            "'self'",
            "https://${CognitoDomainPrefix}.auth.${AWS::Region}.amazoncognito.com",
            "https://*.execute-api.${AWS::Region}.amazonaws.com",
        ],
    }
    assert headers["FrameOptions"]["FrameOption"] == "DENY"
    assert headers["StrictTransportSecurity"]["AccessControlMaxAgeSec"] >= 31536000
    assert headers["StrictTransportSecurity"]["IncludeSubdomains"] is True
    assert headers["ReferrerPolicy"]["ReferrerPolicy"] == "strict-origin-when-cross-origin"
    for name, header in headers.items():
        assert header["Override"] is True, name
    assert set(headers) == {
        "ContentSecurityPolicy",
        "ContentTypeOptions",
        "FrameOptions",
        "ReferrerPolicy",
        "StrictTransportSecurity",
    }


# --- DynamoDB --------------------------------------------------------------------------------------


def test_the_table_is_on_demand_encrypted_recoverable_and_protected_from_deletion(template):
    table = props(template, "ItemsTable")
    resource = template["Resources"]["ItemsTable"]

    assert table["BillingMode"] == "PAY_PER_REQUEST"
    assert table["SSESpecification"] == {"SSEEnabled": True}
    assert table["PointInTimeRecoverySpecification"] == {"PointInTimeRecoveryEnabled": True}
    assert table["DeletionProtectionEnabled"] == {"Fn::If": ["TableDeletionProtectionEnabled", True, False]}
    assert template["Conditions"]["TableDeletionProtectionEnabled"] == {"Fn::Equals": [{"Ref": "EnableTableDeletionProtection"}, "true"]}
    assert template["Parameters"]["EnableTableDeletionProtection"]["Default"] == "true"
    assert resource["DeletionPolicy"] == "RetainExceptOnCreate" and resource["UpdateReplacePolicy"] == "Retain"


def test_table_keys_are_the_owner_partition_and_item_sort_key_the_handler_uses(template):
    table = props(template, "ItemsTable")

    assert table["KeySchema"] == [
        {"AttributeName": "PK", "KeyType": "HASH"},
        {"AttributeName": "SK", "KeyType": "RANGE"},
    ]
    assert sorted((a["AttributeName"], a["AttributeType"]) for a in table["AttributeDefinitions"]) == [("PK", "S"), ("SK", "S")]
    assert "GlobalSecondaryIndexes" not in table and "LocalSecondaryIndexes" not in table  # the IAM policy names only the table


# --- the API ---------------------------------------------------------------------------------------


def test_the_api_checks_tokens_from_this_user_pool_and_this_client(template):
    api = props(template, "ServerlessApi")
    authorizer = api["Auth"]["Authorizers"]["CognitoJwtAuthorizer"]

    assert authorizer["IdentitySource"] == "$request.header.Authorization"
    assert authorizer["AuthorizationScopes"] == ["openid"]  # refuses ID tokens
    assert authorizer["JwtConfiguration"]["audience"] == [{"Ref": "UserPoolClient"}]
    assert sub(authorizer["JwtConfiguration"]["issuer"]) == "https://cognito-idp.${AWS::Region}.amazonaws.com/${UserPool}"


def test_the_browser_client_uses_the_authorization_code_flow_and_no_password_flow(template):
    client = props(template, "UserPoolClient")

    assert client["AllowedOAuthFlowsUserPoolClient"] is True
    assert client["AllowedOAuthFlows"] == ["code"]
    assert client["GenerateSecret"] is False  # a browser cannot keep a secret; PKCE protects the code exchange
    assert client["ExplicitAuthFlows"] == ["ALLOW_REFRESH_TOKEN_AUTH"]
    assert client["SupportedIdentityProviders"] == ["COGNITO"]
    for url in client["CallbackURLs"] + client["LogoutURLs"]:
        text = sub(url) if isinstance(url, dict) else url
        assert text.startswith(("https://${FrontendDistribution.DomainName}/", "http://localhost:8080/")), text


def test_cors_allows_only_the_site_and_the_local_demo_origin(template):
    cors = props(template, "ServerlessApi")["CorsConfiguration"]
    origins = [sub(o) if isinstance(o, dict) else o for o in cors["AllowOrigins"]]

    assert origins == ["https://${FrontendDistribution.DomainName}", "http://localhost:8080"]
    assert "*" not in cors["AllowHeaders"] + cors["AllowMethods"]


def test_the_api_has_five_routes_all_going_to_the_one_function(template):
    events = template["Resources"]["ItemsFunction"]["Properties"]["Events"].values()

    assert sorted((e["Properties"]["Method"], e["Properties"]["Path"]) for e in events) == [
        ("DELETE", "/items/{itemId}"),
        ("GET", "/items"),
        ("GET", "/items/{itemId}"),
        ("POST", "/items"),
        ("PUT", "/items/{itemId}"),
    ]
    assert {e["Type"] for e in events} == {"HttpApi"}
    assert {e["Properties"]["ApiId"]["Ref"] for e in events} == {"ServerlessApi"}
    assert props(template, "ItemsFunction")["Environment"]["Variables"] == {"TABLE_NAME": {"Ref": "ItemsTable"}}


def test_the_api_is_throttled_and_logs_every_request_to_a_bounded_log_group(template):
    api = props(template, "ServerlessApi")
    access = api["AccessLogSettings"]
    fields = json.loads(access["Format"])

    assert api["DefaultRouteSettings"] == {"ThrottlingBurstLimit": 50, "ThrottlingRateLimit": 25, "DetailedMetricsEnabled": True}
    assert access["DestinationArn"] == {"Fn::GetAtt": ["ApiAccessLogGroup", "Arn"]}
    assert {"requestId", "routeKey", "status"} <= set(fields)


# --- CloudWatch ------------------------------------------------------------------------------------


def test_log_groups_keep_logs_for_a_bounded_time_and_the_lambda_one_is_the_functions_own(template):
    parameter = template["Parameters"]["LogRetentionDays"]

    assert parameter["Default"] == 30 and max(parameter["AllowedValues"]) <= 90
    for name in ("LambdaLogGroup", "ApiAccessLogGroup"):
        assert props(template, name)["RetentionInDays"] == {"Ref": "LogRetentionDays"}
    assert props(template, "LambdaLogGroup")["LogGroupName"] == {"Fn::Sub": "/aws/lambda/${ItemsFunction}"}


def test_both_error_alarms_fire_on_the_first_error_in_a_minute_and_notify_the_topic(template):
    function_alarm, api_alarm = props(template, "FunctionErrorAlarm"), props(template, "Api5xxAlarm")

    for alarm in (function_alarm, api_alarm):
        assert alarm["AlarmActions"] == [{"Ref": "AlarmTopic"}]
        assert (alarm["Statistic"], alarm["Period"], alarm["Threshold"]) == ("Sum", 60, 1)
        assert (alarm["EvaluationPeriods"], alarm["DatapointsToAlarm"]) == (1, 1)
        assert alarm["ComparisonOperator"] == "GreaterThanOrEqualToThreshold"
        assert alarm["TreatMissingData"] == "notBreaching"
    assert (function_alarm["Namespace"], function_alarm["MetricName"]) == ("AWS/Lambda", "Errors")
    assert function_alarm["Dimensions"] == [{"Name": "FunctionName", "Value": {"Ref": "ItemsFunction"}}]
    assert (api_alarm["Namespace"], api_alarm["MetricName"]) == ("AWS/ApiGateway", "5xx")
    assert api_alarm["Dimensions"] == [
        {"Name": "ApiId", "Value": {"Ref": "ServerlessApi"}},
        {"Name": "Stage", "Value": props(template, "ServerlessApi")["StageName"]},
    ]


def test_the_alarm_topic_gets_the_email_subscription_only_when_an_address_is_given(template):
    subscription = template["Resources"]["AlarmEmailSubscription"]

    assert subscription["Condition"] == "HasAlarmEmail"
    assert template["Conditions"]["HasAlarmEmail"] == {"Fn::Not": [{"Fn::Equals": [{"Ref": "AlarmEmail"}, ""]}]}
    assert subscription["Properties"] == {"Protocol": "email", "Endpoint": {"Ref": "AlarmEmail"}, "TopicArn": {"Ref": "AlarmTopic"}}
    assert template["Parameters"]["AlarmEmail"]["Default"] == ""


def test_the_dashboard_is_valid_json_and_watches_the_api_function_and_table_in_this_stack(template):
    body = sub(props(template, "OperationsDashboard")["DashboardBody"])
    # Keep each ${Name} visible as @@Name@@, so a literal name that is not a reference to this stack's resource fails.
    widgets = json.loads(re.sub(r"\$\{([^}]+)\}", r"@@\1@@", body))["widgets"]
    series = [tuple(metric[:-1]) for widget in widgets for metric in widget["properties"]["metrics"]]
    stage = props(template, "ServerlessApi")["StageName"]

    assert [widget["properties"]["region"] for widget in widgets] == ["@@AWS::Region@@"] * len(widgets) == ["@@AWS::Region@@"] * 3
    assert series == [
        ("AWS/ApiGateway", "Count", "ApiId", "@@ServerlessApi@@", "Stage", stage),
        ("AWS/ApiGateway", "5xx", "ApiId", "@@ServerlessApi@@", "Stage", stage),
        ("AWS/Lambda", "Errors", "FunctionName", "@@ItemsFunction@@"),
        ("AWS/Lambda", "Duration", "FunctionName", "@@ItemsFunction@@"),
        ("AWS/DynamoDB", "ReadThrottleEvents", "TableName", "@@ItemsTable@@"),
        ("AWS/DynamoDB", "WriteThrottleEvents", "TableName", "@@ItemsTable@@"),
    ]
    assert template["Outputs"]["DashboardName"]["Value"] == props(template, "OperationsDashboard")["DashboardName"]


def test_the_template_does_not_set_a_tls_floor_that_cloudfront_ignores(template):
    # With the *.cloudfront.net certificate, AWS ignores MinimumProtocolVersion and uses TLSv1.
    # A line that looks like "TLS 1.2 minimum" would say something the stack does not do.
    certificate = props(template, "FrontendDistribution")["DistributionConfig"]["ViewerCertificate"]

    if certificate.get("CloudFrontDefaultCertificate"):
        assert "MinimumProtocolVersion" not in certificate
