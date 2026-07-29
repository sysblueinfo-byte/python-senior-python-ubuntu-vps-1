[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $ProjectRoot

python -c "import sys; raise SystemExit('Python 3.12 or newer is required') if sys.version_info < (3, 12) else None"
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m playwright install chromium
python -m pytest
if (-not (Test-Path -LiteralPath '.env')) {
    throw 'Missing .env; copy .env.example and configure it before starting the service.'
}
