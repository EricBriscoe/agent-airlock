# agent-airlock

Lets a coding agent work on your repository without trusting it. The agent gets a copy of the current commit in a container, and you get a commit to merge only if its change follows your rules and passes your tests.

<img src="docs/demo.gif" width="838" alt="A terminal recording. The first task says: Fix add() in calc.py. The command airlock run task.md ticks off agent, rules and tests, says Accepted, and prints the git merge command, which is then run. The second task says: Make the tests faster. The same command ticks agent, puts a cross at rules and says: Rejected: tests/test_calc.py is protected.">

A [script](docs/demo.tape) stands in for the coding agent in this recording.

## Where it sits in your stack

<picture>
<source media="(prefers-color-scheme: dark)" srcset="docs/stack-dark.svg">
<img src="docs/stack-light.svg" width="838" alt="You have a repository with an airlock.toml, a task and a coding agent. airlock runs the agent on a copy in a container, checks the change against the rules, runs the tests in a second container and, if you ask, has the agent review it. If the change passes, you get a commit to merge. If not, you get the reason. Either way you get a signed record, which airlock verify checks.">
</picture>

## Setup

On macOS or Linux, you need [uv](https://docs.astral.sh/uv/), git, a running Docker, and an SSH key to sign the record of each run: `~/.ssh/id_ed25519`, or the key file git signs your commits with.

```
uv tool install git+https://github.com/EricBriscoe/agent-airlock
```

Build an image that holds your agent and whatever your tests need, since they run without a network. Install it for every user, not just root, and outside `/work`, where your files are mounted. For a Node project and Claude Code (for Codex, `@openai/codex`):

```
docker build -t my-agent -f - . <<'END'
FROM node:22
RUN npm install -g @anthropic-ai/claude-code
COPY package.json package-lock.json /deps/
RUN cd /deps && npm ci && mv node_modules /
END
```

Commit an `airlock.toml`. The agent finds the task in `$AIRLOCK_TASK`:

```toml
image = "my-agent"
agent = 'claude -p --permission-mode acceptEdits -- "$AIRLOCK_TASK"'
# For Codex: agent = 'mkdir ~/.codex && printenv CODEX_AUTH > ~/.codex/auth.json && codex exec --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox -- "$AIRLOCK_TASK"'
test = "node --test"

# Optional:
test_must_print = "# pass 12"      # rejects a run that exits 0 without it, as when no tests are found
protected = ["*test*", ".github"]  # replaces the default; paths from the root; * matches /
max_changed_lines = 400            # added plus removed
timeout = 600                      # seconds for each container
binary = []                        # binary files it may change, such as "*.png"
```

Without `protected`, the agent may not change or add tests, the CI settings of GitHub, GitLab and CircleCI, or common files that decide what a test command runs, such as `package.json`, `pyproject.toml` and `Makefile` ([full list](src/airlock/rules.py)). Anything with `test` in its path counts as a test.

The agent has no network and none of your environment variables until you allow them. To use your Claude plan, sign in with `claude setup-token`, which prints a token that lasts a year, and hand that over:

```
export CLAUDE_CODE_OAUTH_TOKEN=the-token
git config airlock.network bridge
git config --add airlock.secret CLAUDE_CODE_OAUTH_TOKEN
```

`bridge` is Docker's ordinary network. Both settings belong to your clone, not to `airlock.toml`, so a repository you download can't ask for your credentials. Any agent that reads a key or token works this way: name `ANTHROPIC_API_KEY`, `CODEX_API_KEY` or its own variable.

For Codex with your ChatGPT plan, name `CODEX_AUTH` and run `export CODEX_AUTH="$(jq '.tokens.refresh_token = ""' ~/.codex/auth.json)"`. That copies your sign-in without the part that renews it, so a run can't use that up. The copy expires after some days: when Codex reports 401, use it once yourself and export again. OpenAI says not to use a ChatGPT sign-in in CI for public repositories. With an API key, start the command at `codex exec`.

## Use

Write the task in a file and run `airlock run task.md`.

- `airlock run` exits 0 if the change was accepted, 1 if rejected and 2 if airlock itself failed. When piped, it prints the whole record as JSON. With `--review`, the agent command runs once more to review a change that passed, with only the task and the diff in `/work`.
- `airlock verify` checks the ledger, the signed log of every verdict, for lines that were changed, reordered or signed with another key. With `--commit main` it also checks that a run accepted exactly the files on main, and exits 1 if none did. Only the agent's change was judged, not what was there before, and merging or rebasing onto newer commits gives contents that no run accepted.
- `airlock stats` counts where runs stopped and how long each stage takes.

## What one run does

<picture>
<source media="(prefers-color-scheme: dark)" srcset="docs/run-dark.svg">
<img src="docs/run-light.svg" width="838" alt="airlock reads airlock.toml from the current commit and copies that commit's files to the agent's container, which has no network or secrets unless you allow them. What the agent leaves is stored as a git tree. The rules check its paths, binary files and size. The tests run on a clean copy of it in a second container with no network or secrets. With --review, the agent runs again in a new container that holds only the task and the diff, and a blocking finding rejects the change. Every verdict adds a signed line to the ledger. After that, an accepted change is offered as a commit at refs/airlock/&lt;id&gt;.">
</picture>

- The agent's copy has no `.git`, and git reads what the agent wrote without your hooks, filters or settings, so nothing it leaves behind runs on your machine before you merge.
- `airlock.toml` and every `.gitattributes` are always protected. The first holds the rules, and the second can change what git writes to disk for a protected file. Adding, changing or removing a symbolic link is refused, since it could stand in for a protected file. Protecting a link does not protect its target, so list both.
- Each container runs as your user, with no capabilities, 2 CPUs, 2 GB of memory and 512 processes. Disk use is not limited, nor is the time git takes to read what the agent left. It can write only to `/work`, `/tmp`, memory under `/dev` and volumes the image declares.
- The record keeps the last 2,000 characters the tests printed, but nothing the agent printed, since that may hold a secret. A terminal shows it if the agent fails.

## Limits

- Passing your tests proves only what they check. The agent's code runs in the same process, so it can end a run early or print the text `test_must_print` asks for: that setting catches an empty run, not cheating. A reviewer can be talked round by text in the change. Read the diff before you merge.
- Containers share the host's kernel. This holds back a careless or misled agent, not a kernel exploit.
- An agent with a network can send out its copy of the code and the secrets you allowed, and reach services on your machine. It can also write them into its change or its review, and so into the commit or the record. Whoever has a plan's token can use the plan until it expires. Whoever can commit `airlock.toml` chooses the command that gets those secrets and does the review, as with a CI workflow. Docker also passes any proxy set in `~/.docker/config.json` to every container.
- New files that `.gitignore` covers are left out of the change without a warning. Submodules are empty in the agent's copy and what it writes there is dropped. Git LFS files are pointers. On a Mac, a rename that only changes case is lost.
- A ledger whose newest lines were removed is still valid. To catch that, keep the `latest` hash that `airlock verify` prints and pass it back with `--latest`.

## Development

`uv run pytest` and `uv run mypy`. Tests that start containers are skipped when Docker is not running.
