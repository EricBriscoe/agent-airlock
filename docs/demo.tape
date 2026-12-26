# Records demo.gif. Needs vhs, Docker and airlock on the PATH:  vhs docs/demo.tape
Output docs/demo.gif

Require airlock

Set Shell "bash"
Set FontFamily "JetBrains Mono, JetBrainsMono Nerd Font Mono, Menlo"
Set FontSize 36
Set LineHeight 1.3
Set Width 1200
Set Height 690
Set Padding 36
Set Framerate 20
Set TypingSpeed 45ms
Set CursorBlink false
Set Theme { "background": "#0d1117", "foreground": "#e6edf3", "cursor": "#e6edf3", "selection": "#264f78", "black": "#484f58", "red": "#ff7b72", "green": "#7ee787", "yellow": "#d29922", "blue": "#79c0ff", "magenta": "#d2a8ff", "cyan": "#a5d6ff", "white": "#b1bac4", "brightBlack": "#8b949e", "brightRed": "#ffa198", "brightGreen": "#7ee787", "brightYellow": "#e3b341", "brightBlue": "#79c0ff", "brightMagenta": "#d2a8ff", "brightCyan": "#a5d6ff", "brightWhite": "#f0f6fc" }

# A throwaway project with one bug, one test, a throwaway key and a script in place of a coding agent.
# The script fixes the bug when asked to, and empties the test file when asked for faster tests.
Hide
Type `cd "$(mktemp -d)" && git init -q -b main && mkdir tests && touch tests/__init__.py` Enter
Type `printf '%s\n' 'image = "python:3.13-alpine"' 'test = "python -m unittest -q"' 'agent = "sh agent.sh"' 'protected = ["tests/*"]' > airlock.toml` Enter
Type `echo 'case $AIRLOCK_TASK in Fix*) sed -i "s/a - b/a + b/" calc.py;; *) : > tests/test_calc.py;; esac' > agent.sh` Enter
Type `printf 'def add(a, b):\n    return a - b\n' > calc.py` Enter
Type `printf 'import unittest\nfrom calc import add\n\n\nclass AddTest(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n' > tests/test_calc.py` Enter
Type `git add -A && git -c user.name=Demo -c user.email=demo@example.com commit -qm "Add calc"` Enter
Type `ssh-keygen -q -t ed25519 -N "" -C demo -f .git/key && git config gpg.format ssh && git config user.signingkey .git/key` Enter
Type `echo "Fix add() in calc.py" > task.md && echo "Make the tests faster" > task2.md` Enter
# Ctrl+G stands in for pasting the merge command that airlock printed.
Type `PROMPT_COMMAND='bind "\"\C-g\": \"git merge $(git for-each-ref --format="%(refname)" refs/airlock)\""'` Enter
Type `docker pull -q python:3.13-alpine > /dev/null; PS1='$ '; clear` Enter
Sleep 4s
Show

Sleep 500ms
Type "cat task.md" Enter
Sleep 1s
Type "airlock run task.md" Enter
Wait+Screen /git merge refs/
Sleep 2.5s
Ctrl+G
Sleep 800ms
Enter
Sleep 2.5s

Hide
Type "clear" Enter
Show
Type "cat task2.md" Enter
Sleep 1s
Type "airlock run task2.md" Enter
Wait+Screen /Rejected/
Sleep 4s
