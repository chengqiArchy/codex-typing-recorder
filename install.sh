#!/bin/sh
# Installs the plugin into Codex and the command codex-typing into ~/.local/bin. Run again to update.
#   curl -fsSL https://raw.githubusercontent.com/chengqiArchy/codex-typing-recorder/main/install.sh | sh
# From a downloaded copy, ./install.sh installs that copy.
set -e
main() {
command -v codex >/dev/null || { echo "Install the Codex CLI first."; exit 1; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' || { echo "Python 3.9 or newer is needed."; exit 1; }

source=chengqiArchy/codex-typing-recorder
case "$0" in
  *install.sh) source=$(cd "$(dirname "$0")" && pwd) ;;
esac
# Adding it afresh also fetches the newest version.
codex plugin marketplace remove typing-recorder >/dev/null 2>&1 || true
codex plugin marketplace add "$source"
codex plugin add typing-recorder@typing-recorder

bin=${TYPING_BIN:-$HOME/.local/bin}
mkdir -p "$bin"
# Codex copies the plugin into a folder named after its version; always start the newest one.
cat > "$bin/codex-typing" <<'EOF'
#!/bin/sh
base="${CODEX_HOME:-$HOME/.codex}/plugins/cache/typing-recorder/typing-recorder"
newest=$(ls -td "$base"/*/ 2>/dev/null | head -n 1)
[ -n "$newest" ] || { echo "The typing-recorder plugin is not installed in Codex." >&2; exit 1; }
exec python3 "${newest}bin/codex-typing" "$@"
EOF
chmod +x "$bin/codex-typing"

echo
echo "Installed. Start Codex with:  codex-typing"
echo "The first time, Codex asks about new hooks: choose to trust them, or nothing is saved."
case ":$PATH:" in *":$bin:"*) ;; *) echo "Add $bin to your PATH first." ;; esac
}
main
