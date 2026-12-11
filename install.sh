#!/bin/sh
# Loop Meter installer.
#   curl -fsSL https://raw.githubusercontent.com/rats234/loop/main/install.sh | sh
# Installs into ~/.loop, adds the `loop` command, and runs `loop on`.
# Undo everything with:  loop off   (and delete ~/.loop if you want it gone)
set -e

REPO_RAW="${LOOP_REPO_RAW:-https://raw.githubusercontent.com/rats234/loop/main}"
DIR="$HOME/.loop"
BIN="$HOME/.local/bin"

say() { printf '%s\n' "$*"; }
fail() { say "Error: $*" >&2; exit 1; }

say "Installing Loop Meter..."

command -v python3 >/dev/null 2>&1 || fail "python3 is needed. On a Mac, run: xcode-select --install"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' \
  || fail "Python 3.8 or newer is needed (you have $(python3 --version 2>&1))."
command -v curl >/dev/null 2>&1 || fail "curl is needed."

mkdir -p "$DIR" "$BIN"

for f in loop_meter.py loop_meter_intercept.py loop_cli.py loop_prices.py; do
  if [ -n "$LOOP_SRC" ]; then                     # installing from local files (e.g. Homebrew)
    cp "$LOOP_SRC/$f" "$DIR/$f.new" || fail "couldn't copy $f"
  else
    curl -fsSL "$REPO_RAW/$f" -o "$DIR/$f.new" || fail "couldn't download $f"
  fi
  mv "$DIR/$f.new" "$DIR/$f"
done

if [ ! -x "$DIR/venv/bin/python" ]; then
  say "Setting up a private Python environment (one time, about a minute)..."
  python3 -m venv "$DIR/venv" || fail "couldn't create a Python environment"
fi
"$DIR/venv/bin/python" -m pip install --quiet --disable-pip-version-check \
  fastapi uvicorn httpx matplotlib || fail "couldn't install the Python packages"

cat > "$DIR/loop" <<EOF
#!/bin/sh
exec "$DIR/venv/bin/python" "$DIR/loop_cli.py" "\$@"
EOF
chmod +x "$DIR/loop"
if [ -n "$LOOP_SRC" ]; then
  exit 0                                          # Homebrew provides the `loop` command itself
fi
ln -sf "$DIR/loop" "$BIN/loop"

# Make sure ~/.local/bin is on PATH for new terminal windows.
case ":$PATH:" in
  *":$BIN:"*) ;;
  *)
    for rc in "$HOME/.zprofile" "$HOME/.bash_profile"; do
      if [ -f "$rc" ] || [ "$rc" = "$HOME/.zprofile" ]; then
        grep -qs 'local/bin' "$rc" || printf '\nexport PATH="$HOME/.local/bin:$PATH"\n' >> "$rc"
      fi
    done
    ;;
esac

say ""
"$DIR/loop" on
say ""
say "Open a new Terminal window to use the 'loop' command (or run: $DIR/loop status).";
