# leo-mcp installer (Windows). Install, update or reinstall: always the same command.
#   powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/manzzaano/leo-code/main/install.ps1 | iex"
# Installs uv if missing, then leo-mcp as a uv tool, and registers it in Claude Code
# (leo-mcp init --user) when the `claude` command exists. Run it again to update: it calls
# `leo-mcp update`, which updates in place and works with Claude sessions open.
$ErrorActionPreference = "Stop"

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "> installing uv (Python tool manager)..."
    Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
    $env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
}

# the old package name (leo-code) owns the same commands: uv refuses to install over it
if (uv tool list 2>$null | Select-String -Pattern '^leo-code ' -Quiet) { uv tool uninstall leo-code }

$env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
if (uv tool list 2>$null | Select-String -Pattern '^leo-mcp ' -Quiet) {
    Write-Host "> leo-mcp is installed: updating..."
    leo-mcp update
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} else {
    Write-Host "> installing leo-mcp..."
    uv tool install leo-mcp
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    $env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
}

if (Get-Command claude -ErrorAction SilentlyContinue) {
    leo-mcp init --user
} else {
    Write-Host "Claude Code not found. Register leo-mcp in your client with: leo-mcp init --client <claude|cursor|opencode|codex>"
}

Write-Host ""
Write-Host "Done. 'leo-mcp doctor' checks the setup. If 'leo-mcp' is not found, open a new terminal."
