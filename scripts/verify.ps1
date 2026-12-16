# 本地基线复测，不发模型请求，也不提交或发布。需 PowerShell 7。
#requires -Version 7
$ErrorActionPreference = 'Stop'
function Invoke-WikiCheck {
    param([string]$Tool, [Parameter(ValueFromRemainingArguments)][string[]]$Arguments)
    & $Tool @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Tool 复测失败，退出码 $LASTEXITCODE"
    }
}

Push-Location (Split-Path -Parent $PSScriptRoot)
try {
    Invoke-WikiCheck uv sync --locked
    Invoke-WikiCheck uv pip check
    $python = Join-Path (Get-Location) '.venv/Scripts/python.exe'
    Invoke-WikiCheck $python -X utf8 -m mypy
    Invoke-WikiCheck $python -X utf8 -m scripts.contract_types --check
    Invoke-WikiCheck $python -X utf8 -m scripts.check_gateway
    Invoke-WikiCheck $python -X utf8 -m unittest scripts.test_gateway -v
    Invoke-WikiCheck npm.cmd --prefix frontend ci --no-audit --no-fund --registry=https://registry.npmjs.org
    Invoke-WikiCheck npm.cmd --prefix frontend ls --all
    Invoke-WikiCheck npm.cmd --prefix frontend run build
    Invoke-WikiCheck npm.cmd --prefix frontend test
    Invoke-WikiCheck $python -X utf8 -m unittest discover -s backend/tests -v
    Invoke-WikiCheck $python -X utf8 -m scripts.check_baseline --screenshots artifacts/verification
    Invoke-WikiCheck $python -X utf8 -m scripts.check_ui
} finally {
    Pop-Location
}
