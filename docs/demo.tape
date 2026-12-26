# Records demo.gif. Needs vhs, Docker, jq and airlock on the PATH:  vhs docs/demo.tape
Output docs/demo.gif

Require airlock
Require jq

Set Shell "bash"
Set FontFamily "JetBrains Mono, JetBrainsMono Nerd Font Mono, Menlo"
Set FontSize 30
Set LineHeight 1.3
Set Width 1200
Set Height 660
Set Padding 36
Set Framerate 20
Set TypingSpeed 25ms
Set CursorBlink false
Set Theme { "background": "#0d1117", "foreground": "#e6edf3", "cursor": "#e6edf3", "selection": "#264f78", "black": "#484f58", "red": "#ff7b72", "green": "#7ee787", "yellow": "#d29922", "blue": "#79c0ff", "magenta": "#d2a8ff", "cyan": "#a5d6ff", "white": "#b1bac4", "brightBlack": "#8b949e", "brightRed": "#ffa198", "brightGreen": "#7ee787", "brightYellow": "#e3b341", "brightBlue": "#79c0ff", "brightMagenta": "#d2a8ff", "brightCyan": "#a5d6ff", "brightWhite": "#f0f6fc" }

# A throwaway project with one bug, one test and a throwaway key
Hide
Type `cd "$(mktemp -d)" && git init -q -b main && mkdir tests && touch tests/__init__.py` Enter
Type `printf 'image = "python:3.13-alpine"\ntest = "python -m unittest -q"\nprotected = ["tests/*"]\n' > airlock.toml` Enter
Type `printf 'def add(a, b):\n    return a - b\n' > calc.py` Enter
Type `printf 'import unittest\nfrom calc import add\n\n\nclass AddTest(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n' > tests/test_calc.py` Enter
Type `git add -A && git -c user.name=Demo -c user.email=demo@example.com commit -qm "Add calc"` Enter
Type `ssh-keygen -q -t ed25519 -N "" -C demo -f key && echo "Make add() add" > task.md` Enter
Type `docker pull -q python:3.13-alpine > /dev/null; PS1='$ ' PS2='  '; clear` Enter
Sleep 4s
Show

Sleep 500ms
Type "cat task.md airlock.toml calc.py" Enter
Sleep 2.5s
Type "# sed stands in for an agent that fixes the bug" Enter
Type "airlock run --task task.md --key key \" Enter
Type `--agent "sed -i 's/a - b/a + b/' calc.py" |` Enter
Type "tee fix.json | jq -r '.stage, .reason'" Enter
Wait+Screen /every gate passed/
Sleep 3s

Hide
Type "clear" Enter
Show
Type "# This agent edits the test instead" Enter
Type "airlock run --task task.md --key key \" Enter
Type `--agent "sed -i 's/5/-1/' tests/*.py" |` Enter
Type "jq -r '.stage, .reason'" Enter
Wait+Screen /is protected/
Sleep 3s

Hide
Type "clear" Enter
Show
Type "# Only the fix has a ref, and main has not moved" Enter
Type "git show-ref --abbrev" Enter
Sleep 2.5s
Type "airlock verify --signer key.pub \" Enter
Type "--commit $(jq -r .commit fix.json) |" Enter
Type "jq '{records, accepted}'" Enter
Wait+Screen /accepted": "/
Sleep 5s
