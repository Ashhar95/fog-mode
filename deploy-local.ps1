param(
    [string]$AlertEmail = "alerts@example.com",
    [string]$Image = "localstack/localstack:4.12",
    [string]$Region = "ap-southeast-2"
)
$ErrorActionPreference = "Stop"
$env:Path = "C:\Program Files\Docker\Docker\resources\bin;$env:LOCALAPPDATA\Programs\Amazon\AWSCLIV2;$env:USERPROFILE\.local\bin;$env:Path"
$env:AWS_ACCESS_KEY_ID = "test"
$env:AWS_SECRET_ACCESS_KEY = "test"
$env:AWS_DEFAULT_REGION = $Region
Remove-Item Env:AWS_PROFILE -ErrorAction SilentlyContinue
$endpoint = "http://localhost:4566"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

if (-not (docker ps -a --filter "name=^fogmode-localstack$" --format "{{.Names}}")) {
    Write-Host "Starting LocalStack ($Image)..."
    docker run -d --name fogmode-localstack -p 4566:4566 -p 4510-4559:4510-4559 `
        -e LAMBDA_IGNORE_ARCHITECTURE=1 -e DISABLE_CORS_CHECKS=1 -e DEBUG=0 `
        -v //var/run/docker.sock:/var/run/docker.sock $Image | Out-Null
} else {
    docker start fogmode-localstack | Out-Null
}

Write-Host "Waiting for LocalStack..."
for ($i = 0; $i -lt 90; $i++) {
    try { $h = Invoke-RestMethod "$endpoint/_localstack/health" -TimeoutSec 2; if ($h.services.cloudformation) { break } } catch {}
    Start-Sleep 2
}

Write-Host "Deploying Fog Mode stack..."
aws cloudformation deploy --endpoint-url $endpoint --region $Region `
    --template-file (Join-Path $here "fog-mode-console.yaml") --stack-name fog-mode `
    --capabilities CAPABILITY_IAM CAPABILITY_AUTO_EXPAND `
    --parameter-overrides "AlertEmail=$AlertEmail" --no-fail-on-empty-changeset
if ($LASTEXITCODE -ne 0) { throw "Deploy failed" }

$outputs = aws cloudformation describe-stacks --endpoint-url $endpoint --region $Region --stack-name fog-mode `
    --query "Stacks[0].Outputs" --output json | ConvertFrom-Json
$outputs | Format-Table OutputKey, OutputValue -AutoSize

$url = ($outputs | Where-Object OutputKey -eq "SaveTripFunctionUrl").OutputValue
if ($url) {
    $html = Join-Path $here "index.html"
    $utf8 = New-Object System.Text.UTF8Encoding $false
    $text = [IO.File]::ReadAllText($html, $utf8) -replace 'const SAVE_TRIP_URL = "[^"]*";', "const SAVE_TRIP_URL = `"$url`";"
    [IO.File]::WriteAllText($html, $text, $utf8)
    Write-Host "index.html now points at $url"
}
Write-Host "Sent alert emails (emulated): $endpoint/_aws/ses"
