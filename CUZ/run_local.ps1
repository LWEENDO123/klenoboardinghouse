param(
    [string]$FirebaseCredentials = "$PSScriptRoot\firebase.json",
    [string]$HostAddress = "0.0.0.0",
    [int]$Port = 8000
)

if (-not (Test-Path $FirebaseCredentials) -and -not (Test-Path "$PSScriptRoot\..\.env")) {
    Write-Error "No Firebase credentials file or project .env file was found."
    Write-Host "Copy .env.example to .env and fill in the Firebase credential value, or run with:"
    Write-Host ".\run_local.ps1 -FirebaseCredentials 'C:\path\to\firebase-service-account.json'"
    exit 1
}

if (Test-Path $FirebaseCredentials) {
    $env:GOOGLE_APPLICATION_CREDENTIALS = (Resolve-Path $FirebaseCredentials).Path
    $env:FIREBASE_CREDENTIALS_PATH = $env:GOOGLE_APPLICATION_CREDENTIALS

    # service-Account.json is an environment bundle in this project. Export
    # its values so payment, email, Firebase, and storage modules can read them.
    $bundleText = (Get-Content -LiteralPath $FirebaseCredentials -Raw).Trim()
    if (-not $bundleText.TrimStart().StartsWith('{')) {
        $bundleText = '{' + $bundleText.TrimEnd(',') + '}'
    }
    $bundle = $bundleText | ConvertFrom-Json
    foreach ($property in $bundle.PSObject.Properties) {
        if ($null -ne $property.Value) {
            [Environment]::SetEnvironmentVariable($property.Name, [string]$property.Value, 'Process')
        }
    }
    $env:GOOGLE_APPLICATION_CREDENTIALS = (Resolve-Path $FirebaseCredentials).Path
    $env:FIREBASE_CREDENTIALS_PATH = $env:GOOGLE_APPLICATION_CREDENTIALS
}
$env:BASE_URL = "http://127.0.0.1:$Port"
$env:LOCAL_STORAGE_DIR = Join-Path $PSScriptRoot "local_storage"

Set-Location (Split-Path $PSScriptRoot -Parent)
Write-Host "Starting Kleno FastAPI on http://$HostAddress`:$Port"
Write-Host "Phone API URL: http://192.168.43.168`:$Port"
python -m uvicorn CUZ.main:app --host $HostAddress --port $Port
