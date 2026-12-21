#!/bin/sh
# leo-mcp installer (macOS/Linux). Install, update or reinstall: always the same command.
#   curl -fsSL https://raw.githubusercontent.com/manzzaano/leo-code/main/install.sh | sh
# Installs uv if missing, then leo-mcp as a uv tool, and registers it in Claude Code
# (leo-mcp init --user) when the `claude` command exists. Run it again to update: it calls
# `leo-mcp update`, which updates in place and works with Claude sessions open.
set -eu

if ! command -v uv >/dev/null 2>&1; then
    echo "> installing uv (Python tool manager)..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
fi

# the old package name (leo-code) owns the same commands: uv refuses to install over it
if uv tool list 2>/dev/null | grep -q '^leo-code '; then
    uv tool uninstall leo-code
fi

export PATH="$HOME/.local/bin:$PATH"
if uv tool list 2>/dev/null | grep -q '^leo-mcp '; then
    echo "> leo-mcp is installed: updating..."
    leo-mcp update
else
    echo "> installing leo-mcp..."
    uv tool install leo-mcp
    export PATH="$HOME/.local/bin:$PATH"
fi

if command -v claude >/dev/null 2>&1; then
    leo-mcp init --user
else
    echo "Claude Code not found. Register leo-mcp in your client with: leo-mcp init --client <claude|cursor|opencode|codex>"
fi

echo
echo "Done. 'leo-mcp doctor' checks the setup. If 'leo-mcp' is not found, open a new shell."
