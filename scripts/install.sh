#!/usr/bin/env bash
# Lightweight installer for github-workspace-mcp on Linux VPS (10GB disk friendly)
set -euo pipefail

INSTALL_DIR="${INSTALL_DIR:-$HOME/github-workspace-mcp}"
REPO_URL="${REPO_URL:-https://github.com/cheese1QAQ/github-workspace-mcp.git}"

echo "==> Checking uv..."
if ! command -v uv >/dev/null 2>&1; then
  echo "Installing uv..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi

if [ -d "$INSTALL_DIR/.git" ]; then
  echo "==> Updating existing checkout at $INSTALL_DIR..."
  git -C "$INSTALL_DIR" pull --ff-only
elif [ -f "./pyproject.toml" ] && grep -q 'name = "github-workspace-mcp"' ./pyproject.toml; then
  INSTALL_DIR="$(pwd)"
  echo "==> Installing from current directory: $INSTALL_DIR"
else
  echo "==> Cloning $REPO_URL into $INSTALL_DIR..."
  git clone --depth 1 "$REPO_URL" "$INSTALL_DIR"
fi

cd "$INSTALL_DIR"
echo "==> Syncing Python runtime & dependencies..."
uv sync --no-dev

WRAPPER_DIR="$HOME/.local/bin"
mkdir -p "$WRAPPER_DIR"
cat > "$WRAPPER_DIR/gw-mcp" << EOF
#!/usr/bin/env bash
exec "$(command -v uv)" run --project "$INSTALL_DIR" gw-mcp "\$@"
EOF
chmod +x "$WRAPPER_DIR/gw-mcp"

echo ""
echo "Installed gw-mcp wrapper at: $WRAPPER_DIR/gw-mcp"
echo "Make sure $WRAPPER_DIR is in your PATH, then run:"
echo "  gw-mcp init"
echo "  gw-mcp doctor"
