# Serverless Web Application

A small, multi-user notes app built with an AWS SAM backend and a static browser frontend. The HTTP API requires Cognito-issued JWTs. Lambda derives the owner from API Gateway's verified `sub` claim, and every DynamoDB key is scoped to that owner.

## See it work

No AWS account is needed. With Python 3.12:

```bash
pip install -r requirements-dev.txt
python scripts/local.py
```

Open <http://localhost:8080>, pick a demo user, and create, edit and delete notes. Sign out and pick the other user to see that notes are private to each account.

![The notes app running locally, with one note being edited](docs/local-demo.png)

*Running locally. The frontend and Lambda handler are the project code. Sign-in, API Gateway and DynamoDB are stand-ins on your computer, so this is not evidence of an AWS deployment.*

| Part of the project | Where | Checked by |
| --- | --- | --- |
| Lambda request handling and per-user data | `src/app.py` | handler tests and browser tests, with in-memory DynamoDB |
| API Gateway sign-in on every route | `template.yaml` | template test and `cfn-lint` |
| IAM access limited to the one table | `template.yaml` | template test |
| Private encrypted frontend bucket, HTTPS redirect, security headers | `template.yaml` | template test and `cfn-lint` |
| DynamoDB encryption, recovery and deletion protection | `template.yaml` | template test and `cfn-lint` |
| CloudWatch logs, alarms and dashboard | `template.yaml` | template test and `cfn-lint` |

## What is included

- Amazon Cognito user pool and managed login using OAuth authorization code flow with PKCE.
- API Gateway HTTP API with a JWT authorizer, CORS allow-list, access logs, throttling and detailed route metrics.
- Python 3.12 Lambda function with create, list, get, update and delete endpoints.
- DynamoDB on-demand table with encryption, point-in-time recovery, deletion protection and owner-partitioned keys.
- Private, encrypted S3 frontend bucket served through CloudFront Origin Access Control (OAC), HTTPS redirect and browser security headers.
- CloudWatch dashboard, Lambda/API error alarms, bounded log retention, and an optional SNS email subscription.

## Architecture and data shape

```text
Browser -- OAuth PKCE --> Cognito Hosted UI
Browser -- JWT --> API Gateway HTTP API --> Lambda --> DynamoDB
   |
   +-- HTTPS --> CloudFront --> private S3 origin (OAC)
                         \
                          +-- security headers / static client
```

Each item has the following DynamoDB shape:

| Key/attribute | Meaning |
| --- | --- |
| `PK` | `USER#<Cognito sub>`; isolates every user's partition |
| `SK` | `ITEM#<32 hex characters>`; creation time in milliseconds, then random, so items sort by age |
| `itemId` | Public item identifier returned by the API |
| `title`, `description` | User-provided text |
| `createdAt`, `updatedAt` | UTC timestamps |

The handler never takes an owner ID from the path or body. It uses the `sub` claim inserted into the HTTP API request context after JWT validation, and performs reads and writes against that user's partition key.

## API

All routes require a valid Cognito access token in `Authorization: Bearer <token>`.

| Method | Route | Result |
| --- | --- | --- |
| `GET` | `/items` | List up to 50 of the signed-in user's items, newest first; returns `nextToken` when another page exists |
| `POST` | `/items` | Create an item from `{ "title": "..." }`, optionally including `description` |
| `GET` | `/items/{itemId}` | Read one of the signed-in user's items |
| `PUT` | `/items/{itemId}` | Replace `title` and `description` |
| `DELETE` | `/items/{itemId}` | Delete one of the signed-in user's items |

`title` is required and limited to 120 characters. `description` is optional, defaults to an empty string, and is limited to 2,000 characters. Unknown body fields are rejected. IDs are generated server-side.

## Deploy

Prerequisites: AWS CLI v2, AWS SAM CLI, Python 3.12, and an AWS profile with permission to create the listed services and IAM roles. Use a non-production account first; this stack creates billable resources including a CloudFront distribution and a Cognito domain.

1. From this project directory, run `sam build`.
2. Deploy interactively with `sam deploy --guided`. Choose a stack name, region, a globally unique `CognitoDomainPrefix`, and optionally `AlarmEmail`. For a first deployment, answer `false` for `EnableTableDeletionProtection` and `INACTIVE` for `UserPoolDeletionProtection`: deletion protection also stops CloudFormation from cleaning up if stack creation fails. After the stack is created, deploy again with `true` and `ACTIVE`. SAM will ask for the required IAM capability and store the chosen defaults in `samconfig.toml`; do not commit account-specific configuration.
3. If you provided `AlarmEmail`, confirm the AWS SNS subscription from the inbox before expecting alarm notifications.
4. Publish the frontend from PowerShell:

   ```powershell
   .\scripts\publish-frontend.ps1 -StackName serverless-items -Region us-east-1
   ```

   Replace the stack name and region with your deployment values. The script reads stack outputs, generates the ignored `web/config.js`, uploads the static files, and invalidates CloudFront. The browser client ID is public by design; this is a public OAuth client and has no embedded client secret.

5. Create a user as an administrator. The pool disables self sign-up. Retrieve `UserPoolId` from the stack outputs, then use the AWS Cognito console or `aws cognito-idp admin-create-user` to invite a user. The user must complete the initial password change before signing in.
6. Open the `FrontendUrl` stack output. Sign in and create a note. Check the CloudWatch dashboard named by the `DashboardName` output.

The static app uses the Cognito hosted login page and exchanges the authorization code with PKCE. Access tokens are kept in `sessionStorage` and cleared on sign-out or API `401` responses. No browser token is written to DynamoDB or application logs.

## Local development

`python scripts/local.py` (above) serves `web/` and runs `src/app.py` without AWS. Use `--port` to change the port. Data is lost when it stops.

To use the local frontend against a deployed API instead, run the publish script to generate `web/config.js`, then serve `web/` on `http://localhost:8080` with `python -m http.server 8080 --directory web`. That origin is in the API CORS and Cognito callback allow-lists.

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

The tests call the handler against [moto](https://github.com/getmoto/moto), an in-memory DynamoDB stand-in, including checks that one user cannot read, change or delete another user's item. They also run `cfn-lint` and read `template.yaml`, and fail if the template stops saying what this README says: sign-in on every route, IAM limited to the table, the private frontend bucket and CloudFront settings, table protections, the CORS list, throttling, alarms and the dashboard. That checks the text of the template, not what AWS does with it. Real API Gateway, Cognito and IAM behaviour is not exercised.

The browser tests drive the local app in Chromium and are skipped unless Playwright is installed:

```bash
pip install -r requirements-e2e.txt
python -m playwright install chromium
python -m pytest -q tests/test_browser.py
```

## Operations and cleanup

- CloudWatch retains API and Lambda logs for the configured 30-day default. The dashboard includes API request/5xx counts, Lambda errors/duration, and DynamoDB throttles. Alarms notify the optional SNS topic.
- DynamoDB is pay-per-request and has point-in-time recovery enabled. DynamoDB deletion protection and the CloudFormation retain policy are deliberate safeguards; retain the table or remove those protections only after deciding how to preserve its data.
- S3 versioning is on, with noncurrent frontend versions expired after 30 days. The frontend contains no user data; user records stay in DynamoDB.
- Before deleting the stack, update it with `EnableTableDeletionProtection=false` and `UserPoolDeletionProtection=INACTIVE`. The table is retained on stack deletion, so CloudFormation leaves it behind after stack removal; delete that retained table separately only if its data is no longer needed. Empty the frontend bucket (`aws s3 rm s3://<bucket-name> --recursive`) before deleting the stack. CloudFront distribution deletion can take several minutes.
- Cognito MFA is `OPTIONAL` with authenticator-app (TOTP) codes. Require it (`ON`) before using this pattern for sensitive production data. Apply account-level AWS budgets and review regional service pricing before deployment.

## Deliberate limits and remaining production work

- This repository is an API-backed notes demonstration, not a regulated-data design. It does not include custom domains, WAF, a multi-region failover plan, organization-level account controls, or a production user lifecycle workflow. The site uses CloudFront's own `*.cloudfront.net` certificate, for which CloudFront accepts TLS 1.0 and later; requiring TLS 1.2 needs a custom domain with an ACM certificate. The Content Security Policy permits API Gateway endpoints in the selected Region; the JWT authorizer and owner-scoped data access still enforce API access.
- The browser client is a compact demonstration. Add a supported frontend build/dependency workflow and accessibility review before product use.
- CloudWatch alarms notify on the first API 5xx or Lambda error in a one-minute period; tune thresholds and escalation policies for a real service.
- No AWS account, region, Cognito domain prefix, alarm email, deployed endpoint, or live verification evidence is supplied. Those values remain deployment-time inputs.

## Verification status

Infrastructure and application code are provided for review. This workspace has not deployed the stack, authenticated a live user, or exercised the endpoints against AWS. Deployment needs your AWS account, chosen region, a unique Cognito prefix, and an authorized AWS profile.

## AWS references

- [AWS SAM HTTP API resource](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/sam-resource-httpapi.html)
- [AWS SAM JWT authorizer example](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/serverless-controlling-access-to-apis-oauth2-authorizer.html)
- [Cognito authorization code grant with PKCE](https://docs.aws.amazon.com/cognito/latest/developerguide/using-pkce-in-authorization-code.html)
