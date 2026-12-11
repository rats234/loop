class LoopMeter < Formula
  desc "See how much your AI coding agent spends re-reading its own history"
  homepage "https://github.com/rats234/loop"
  url "https://github.com/rats234/loop.git",
      revision: "b6ef2d2723fb5d7b3b67c479f6a116f9cd69c5af"
  version "0.3.0"
  license "MIT"
  head "https://github.com/rats234/loop.git", branch: "main"

  depends_on :macos

  FILES = %w[install.sh loop_meter.py loop_meter_intercept.py loop_cli.py loop_prices.py].freeze

  def install
    libexec.install FILES
    # The `loop` command keeps ~/.loop in step with this version, then runs it.
    # First run (and the first run after `brew upgrade`) sets up ~/.loop from these files.
    (bin/"loop").write <<~SH
      #!/bin/sh
      SRC="#{libexec}"
      DIR="$HOME/.loop"
      need=0
      [ -x "$DIR/venv/bin/python" ] || need=1
      for f in loop_meter.py loop_meter_intercept.py loop_cli.py loop_prices.py; do
        cmp -s "$SRC/$f" "$DIR/$f" || need=1
      done
      if [ "$need" = 1 ]; then
        echo "Setting up Loop Meter (first run after install or upgrade)..."
        LOOP_SRC="$SRC" sh "$SRC/install.sh" >/dev/null || exit 1
        if [ -f "$HOME/Library/LaunchAgents/com.loopmeter.meter.plist" ] && [ "$1" != "off" ]; then
          "$DIR/loop" on >/dev/null 2>&1
        fi
      fi
      exec "$DIR/loop" "$@"
    SH
  end

  def caveats
    <<~EOS
      Start Loop in the background and connect Claude Code:
        loop on

      Check what it measured:   loop status
      Undo everything:          loop off
    EOS
  end

  test do
    FILES.each { |f| assert_predicate libexec/f, :exist? }
    assert_predicate bin/"loop", :executable?
  end
end
