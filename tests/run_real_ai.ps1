# Real check of the planning AI. The key goes from Azure into this window's memory only:
# it is never shown, never written to a file, and is cleared at the end.
param([string]$Copy = "", [switch]$FixedDraft, [switch]$Matrix)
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
    $target = "tests/test_real_ai.py"
    if ($FixedDraft -or $Matrix) {
        $target = "tests/test_fixed_suggestions.py::test_draft_crowded_real_ai"
        $env:THERAPY_SCHEDULER_DATABASE_URL = "sqlite:///:memory:"
        $env:MAIN_WORKFLOW_ENABLED = "false"
        $env:FLOW_TEST_LIVE = "false"
    }
    if ($Matrix) {
        $target = "tests/test_fixed_draft_matrix.py"
        $env:REAL_FIXED_MATRIX = "1"
        $env:REAL_FIXED_LONG = "1"
    }
    & .\.venv\Scripts\python.exe -m pytest $target -s -q -p no:cacheprovider --tb=short
} finally {
    "MOVE_AI_API_KEY", "REAL_AI_CHECK", "REAL_AI_COPY", "REAL_FIXED_MATRIX", "REAL_FIXED_LONG" | ForEach-Object { Remove-Item "Env:$_" -ErrorAction SilentlyContinue }
}
