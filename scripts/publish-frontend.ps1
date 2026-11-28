param(
  [Parameter(Mandatory = $true)]
  [string] $StackName,

  [string] $Region = "us-east-1"
)

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot
$webPath = Join-Path $projectRoot "web"

$outputsJson = aws cloudformation describe-stacks `
  --stack-name $StackName `
  --region $Region `
  --query "Stacks[0].Outputs" `
  --output json
if ($LASTEXITCODE -ne 0) {
  throw "Could not read CloudFormation outputs for stack '$StackName'."
}

$outputs = @{}
foreach ($entry in ($outputsJson | ConvertFrom-Json)) {
  $outputs[$entry.OutputKey] = $entry.OutputValue
}
$required = @("ApiBaseUrl", "CognitoHostedUiBaseUrl", "UserPoolClientId", "FrontendBucketName", "FrontendDistributionId")
foreach ($key in $required) {
  if (-not $outputs.ContainsKey($key) -or [string]::IsNullOrWhiteSpace($outputs[$key])) {
    throw "CloudFormation output '$key' is missing. Check the stack name and region."
  }
}

$config = [ordered]@{
  apiBaseUrl = $outputs["ApiBaseUrl"]
  cognitoDomain = $outputs["CognitoHostedUiBaseUrl"]
  clientId = $outputs["UserPoolClientId"]
}
$configJson = $config | ConvertTo-Json -Compress
$configPath = Join-Path $webPath "config.js"
$utf8NoBom = New-Object -TypeName System.Text.UTF8Encoding -ArgumentList @($false)
[System.IO.File]::WriteAllText($configPath, "window.APP_CONFIG = $configJson;", $utf8NoBom)

aws s3 sync $webPath "s3://$($outputs['FrontendBucketName'])" `
  --delete `
  --exclude "config.js.example" `
  --region $Region
if ($LASTEXITCODE -ne 0) {
  throw "Frontend upload failed."
}

aws cloudfront create-invalidation `
  --distribution-id $outputs["FrontendDistributionId"] `
  --paths "/*" `
  --region $Region | Out-Null
if ($LASTEXITCODE -ne 0) {
  throw "CloudFront cache invalidation failed."
}

Write-Host "Published frontend to $($outputs['FrontendUrl'])"
