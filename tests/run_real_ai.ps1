# Real check of the planning AI. The key goes from Azure into this window's memory only:
# it is never shown, never written to a file, and is cleared at the end.
param([string]$Copy = "")
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
$env:AZURE_CONFIG_DIR = "$env:USERPROFILE\.azure-thanal"
try {
    $env:MOVE_AI_API_KEY = (az containerapp secret show -g thanal-rg -n thanalapp --secret-name move-ai-api-key --query value -o tsv --only-show-errors)
    if (-not $env:MOVE_AI_API_KEY) { throw "The key could not be read. Sign in first: az login" }
    $env:MOVE_AI_URL = "https://itser-mwvocto4-southindia.cognitiveservices.azure.com/openai/v1/responses"
    $env:MOVE_AI_MODEL = "gpt-6.2-sol"
    $env:MOVE_AI_REASONING_EFFORT = "medium"
    $env:MOVE_AI_TIMEOUT_SECONDS = "150"
    $env:THERAPY_SCHEDULER_LOAD_LOCAL_ENV = "false"
    $env:REAL_AI_CHECK = "1"
    $env:REAL_AI_COPY = $Copy
    $env:PYTHONIOENCODING = "utf-8"
    [Console]::OutputEncoding = [Text.Encoding]::UTF8
    & .\.venv\Scripts\python.exe -m pytest tests/test_real_ai.py -s -q -p no:cacheprovider --tb=short
} finally {
    "MOVE_AI_API_KEY", "REAL_AI_CHECK", "REAL_AI_COPY" | ForEach-Object { Remove-Item "Env:$_" -ErrorAction SilentlyContinue }
}
