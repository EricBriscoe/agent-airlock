# agent-airlock

Lets a coding agent work on your repository without trusting it. The agent gets a copy in a container, and you get a commit to merge only if its change follows your rules and passes your tests.

<img src="docs/demo.gif" width="838" alt="A terminal recording. The first task says: Fix add() in calc.py. The command airlock run task.md ticks off agent, policy and tests, says Accepted, and prints the git merge command, which is then run. The second task says: Make the tests faster. The same command ticks agent, puts a cross at policy and says: Rejected: tests/test_calc.py is protected.">

A [script](docs/demo.tape) stands in for the coding agent in this recording.

## Where it sits in your stack

<picture>
<source media="(prefers-color-scheme: dark)" srcset="docs/stack-dark.svg">
<img src="docs/stack-light.svg" width="838" alt="You bring a task file, a repository with an airlock.toml that names your coding agent, and an SSH key. Step 1: you, a script or CI run airlock run task.md. It runs the agent and then the tests in two Docker containers, and asks the Claude API for a review if you pass --review. An accepted change becomes one commit at refs/airlock/&lt;id&gt;. Step 2: you merge it with git when you choose. Every run adds one signed line to .git/airlock/ledger.jsonl. Step 3: you or CI check that ledger with airlock verify.">
</picture>

## Setup

You need [uv](https://docs.astral.sh/uv/), git, Docker and an SSH key.

```
uv tool install 'git+https://github.com/EricBriscoe/agent-airlock[claude]'
```

Build an image that holds your agent and everything your tests need. For Claude Code:

```
docker build -t my-agent - <<'END'
FROM node:22
RUN npm install -g @anthropic-ai/claude-code
END
```

Commit an `airlock.toml`:

```toml
image = "my-agent"
agent = 'claude -p "$AIRLOCK_TASK" --permission-mode acceptEdits'
test = "npm test"
protected = ["test/*", ".github/*"]    # what the agent may not change
```

Let the agent reach its model. By default it has no network and none of your environment variables:

```
git config airlock.network bridge
git config airlock.secret ANTHROPIC_API_KEY
```

These two live in your clone and not in `airlock.toml`, so a repository you download can't ask for your credentials.

## Use

Write the task in a file and run it:

```
$ airlock run task.md
✓ agent   0.3s
✓ policy  0.0s
✓ tests   0.4s

Accepted. To merge it:

  git merge refs/airlock/2570d06c12cc
```

Your branches and files stay as they are until you merge.

- `airlock run` prints those lines to a person, and one JSON record when piped or given `--json`. It exits 0 if accepted, 1 if rejected, 2 if airlock itself failed. With `--review`, Claude also reviews a change that passes its tests.
- `airlock verify` checks that no line of the ledger was changed, reordered or signed by another key. With `--commit main` it also exits 1 unless main's exact contents were accepted.
- `airlock stats` counts where runs stopped and how long each stage takes.
- `airlock eval` scores the reviewer on seven small diffs, four with a planted defect. Run it before changing the prompt or the model.

`--help` lists the options. `--review` and `eval` make paid API calls and need `ANTHROPIC_API_KEY`, or a sign-in with the [ant CLI](https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart).

`airlock.toml` can also set:

| | Default | |
| --- | --- | --- |
| `max_changed_lines` | 400 | Lines added plus lines removed |
| `timeout` | 600 | Seconds for the agent, and again for the tests |
| `binary` | none | Binary files the agent may change. Git leaves their contents out of a diff, so neither the size limit nor the reviewer sees them. |

## What one run does

<picture>
<source media="(prefers-color-scheme: dark)" srcset="docs/run-dark.svg">
<img src="docs/run-light.svg" width="838" alt="On the host, airlock loads airlock.toml from the base commit and exports that commit's files to the agent's container. That container has no network unless you allow one, and gets only the task and the secrets you allow. What the agent leaves is stored as a git tree. The policy checks its paths, binary files and size. The tests then run on that tree's files in a second container with no network or secrets, unless the cache has the result. With --review, the task and diff go from the host to the Claude API, and a blocking finding rejects the change. An accepted change is committed at refs/airlock/&lt;id&gt;. Every run, accepted or rejected, adds a signed record to the ledger.">
</picture>

- The agent's copy has no `.git`, so it cannot touch history, hooks or other branches.
- The rules come from the base commit, and `airlock.toml` is always protected, so an agent cannot loosen them.
- Both containers run as your user, with no capabilities, a read-only filesystem outside `/work` and `/tmp`, 2 CPUs, 2 GB of memory and 512 processes.
- A test result is reused when the image, test command and files are all the same. If a flaky test left a wrong one, delete `.git/airlock/cache`.
- The record names what ran and what came out by hash: the base, image, command, task, resulting files and test output. It leaves out the agent's own output, which may hold a secret.

## Limits

- Containers share the host's kernel. This holds back a careless or misled agent, not a kernel exploit.
- An agent with a network can send out its copy of the code and the secrets you allowed. Whoever can commit `airlock.toml` chooses the command that gets them, as with a CI workflow.
- The reviewer reads text the agent wrote and can be talked round. So it runs last and can only reject.
- A new file that `.gitignore` covers is left out of the change without a warning.
- A merge or rebase onto newer commits gives contents that were never tested, so `airlock verify --commit` finds no record of them.
- The ledger is as trustworthy as the signing key and the place you keep it. Removing its newest lines leaves a valid ledger. To catch that, keep the `latest` hash that `airlock verify` prints and pass it back with `--latest`.

## Development

```
uv run --extra claude pytest
uv run --extra claude mypy
```

Tests that start containers are skipped when Docker is not running.
