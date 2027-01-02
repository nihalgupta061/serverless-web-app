# Serverless Web Application

[![ci](https://github.com/nihalgupta061/serverless-web-app/actions/workflows/ci.yml/badge.svg)](https://github.com/nihalgupta061/serverless-web-app/actions/workflows/ci.yml)

A multi-user notes app on AWS Lambda, API Gateway and DynamoDB, with Cognito sign-in, least-privilege IAM and CloudWatch monitoring, defined in one AWS SAM template.

![The notes app running locally, with one note being edited](docs/local-demo.png)

```mermaid
flowchart LR
    B[Browser] -->|HTTPS| CF[CloudFront] --> S3[(private S3<br/>static site)]
    B -->|sign in, PKCE| C[Cognito]
    B -->|access token| API[API Gateway HTTP API<br/>JWT authorizer, throttling]
    API --> L[Lambda<br/>Python 3.12] --> D[(DynamoDB<br/>one partition per user)]
    API -.-> CW[CloudWatch<br/>logs, alarms, dashboard]
    L -.-> CW
    CW --> SNS[SNS email]
```

## Run it locally (no AWS account)

```bash
pip install -r requirements-dev.txt
python scripts/local.py
```

Open <http://localhost:8080>, pick a demo user, and create, edit and delete notes. Sign out and pick the other user to see that notes are private to each account. The frontend and Lambda handler are the project code; sign-in, API Gateway and DynamoDB are stand-ins on your computer.

## Design decisions

| Decision | Why |
| --- | --- |
| The owner comes from the token's verified `sub` claim, never from the request | A user cannot ask for someone else's data by editing a URL or body. |
| `PK = USER#<sub>`, `SK = ITEM#<time + random>` | Listing is a `Query` on one partition, newest first, 50 per page. No `Scan`, no extra index. |
| Updates and deletes are conditional | Editing a missing item returns 404 instead of creating it. |
| The API requires the `openid` scope | Only access tokens work; ID tokens have no scopes. |
| Authorization code flow with PKCE, no client secret | A browser cannot keep a secret. |
| The Lambda role allows five item actions on one table | No `Scan`, no table administration. |
| HTTP API, on-demand DynamoDB | Built-in JWT check and no capacity to plan for a small app. |

Also in the template: point-in-time recovery, deletion protection, a private encrypted S3 origin, browser security headers, request throttling, and alarms on Lambda errors and API 5xx.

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

Prerequisites: AWS CLI v2, AWS SAM CLI, Python 3.12, and an AWS profile with permission to create the listed services and IAM roles. Use a non-production account first.

1. From this project directory, run `sam build`.
2. Deploy interactively with `sam deploy --guided`. Choose a stack name, region, a globally unique `CognitoDomainPrefix`, and optionally `AlarmEmail`. For a first deployment, answer `false` for `EnableTableDeletionProtection` and `INACTIVE` for `UserPoolDeletionProtection`: deletion protection also stops CloudFormation from cleaning up if stack creation fails. After the stack is created, deploy again with `true` and `ACTIVE`. SAM will ask for the required IAM capability and store the chosen defaults in `samconfig.toml`; do not commit account-specific configuration.
3. If you provided `AlarmEmail`, confirm the AWS SNS subscription from the inbox before expecting alarm notifications.
4. Publish the frontend from PowerShell:

   ```powershell
   .\scripts\publish-frontend.ps1 -StackName serverless-items -Region us-east-1
   ```

   Replace the stack name and region with your deployment values. The script reads stack outputs, generates the ignored `web/config.js`, uploads the static files, and invalidates CloudFront. The browser client ID is public by design; this is a public OAuth client and has no embedded client secret.

5. Create a user as an administrator. The pool disables self sign-up. Retrieve `UserPoolId` from the stack outputs, then invite a user:

   ```powershell
   aws cognito-idp admin-create-user --user-pool-id USER_POOL_ID --username you@example.com --user-attributes Name=email,Value=you@example.com Name=email_verified,Value=true --region us-east-1
   ```

   Cognito emails a temporary password. The user changes it at first sign-in.
6. Open the `FrontendUrl` stack output. Sign in and create a note. Check the CloudWatch dashboard named by the `DashboardName` output.

The static app uses the Cognito hosted login page and exchanges the authorization code with PKCE. Access tokens are kept in `sessionStorage` and cleared on sign-out or API `401` responses. No browser token is written to DynamoDB or application logs.

## Cost and teardown

Every service here can charge you, depending on use. Set an AWS budget before deploying.

1. Deploy once more with `EnableTableDeletionProtection=false` and `UserPoolDeletionProtection=INACTIVE`.
2. Empty the site bucket: `aws s3 rm s3://<bucket-name> --recursive`. It is versioned, so also delete old versions in the S3 console.
3. Run `sam delete`.

The items table is retained on purpose. Delete it by hand only if you no longer need the data.

## Known limits

- Updates are last-write-wins; two tabs editing one note do not detect each other.
- No custom domain, WAF, multi-region failover or self sign-up. CloudFront's default certificate accepts TLS 1.0 and later; a TLS 1.2 minimum needs your own domain.
- The access token is kept in `sessionStorage` and expires after an hour; then you sign in again.
- MFA is optional. Require it before storing anything sensitive.

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

Handler tests run against [moto](https://github.com/getmoto/moto), including checks that one user cannot read, change or delete another's item. Template tests run `cfn-lint` and AWS's SAM transform, and fail if `template.yaml` stops matching this README.

Browser tests drive the local app in Chromium:

```bash
pip install -r requirements-e2e.txt
python -m playwright install chromium
python -m pytest -q tests/test_browser.py
```

**Not deployed:** no AWS stack has been created, so live Cognito, API Gateway and IAM behaviour is untested.
