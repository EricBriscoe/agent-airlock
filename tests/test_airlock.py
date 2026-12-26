import json
import re
import shutil
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from airlock import ledger, pipeline, policy, repo, sandbox

FIX = "echo hello > greeting.txt"
DOCKER = shutil.which("docker") is not None and subprocess.run(["docker", "info"], capture_output=True).returncode == 0


class Local(sandbox.Docker):
    """Runs commands on the host with no isolation: for testing the steps around the sandbox, never for an agent."""

    def __init__(self):
        self.commands, self.settings = [], []

    def image_id(self, image):
        return "sha256:local"

    def run(self, image, command, workdir, *, env={}, network="none", timeout=600.0):
        self.commands.append(command)
        self.settings.append((dict(env), network))
        started = time.monotonic()
        done = subprocess.run(command, shell=True, cwd=workdir, capture_output=True, text=True)
        return sandbox.Run(done.returncode, done.stdout + done.stderr, time.monotonic() - started)


@pytest.fixture(params=[Local, pytest.param(sandbox.Docker, marks=pytest.mark.docker)])
def box(request):
    if request.param is sandbox.Docker and not DOCKER:
        pytest.skip("Docker is not running")
    return request.param()


@pytest.fixture
def project(tmp_path):
    """A repository whose one test fails until greeting.txt says hello."""
    root = tmp_path / "project"
    root.mkdir()
    (root / "airlock.toml").write_text('image = "alpine:3"\ntest = "sh test.sh"\nprotected = ["test.sh"]\n')
    (root / "greeting.txt").write_text("helo\n")
    (root / "test.sh").write_text('test "$(cat greeting.txt)" = hello\n')
    repo.git(root, "init", "-q", "-b", "main")
    commit(root)
    return root


def commit(root):
    repo.git(root, "add", "-A")
    repo.git(root, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "-m", "Change")


@pytest.fixture
def key(tmp_path):
    path = tmp_path / "runner"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)], check=True)
    return path


def run(project, agent, key, box, **options):
    return pipeline.run(project, "Fix the greeting.", agent, key=key, state=project.parent / "state", box=box, **options)[0]


# --- The pipeline ------------------------------------------------------------

def test_a_change_that_passes_is_committed_under_its_own_ref(project, key, box):
    record = run(project, FIX, key, box)
    assert (record["verdict"], record["stage"]) == ("accepted", "accepted")
    assert record["changed"] == ["greeting.txt"] and record["changed_lines"] == 2
    assert repo.git(project, "show", f"refs/airlock/{record['task']}:greeting.txt") == "hello\n"
    assert repo.git(project, "rev-parse", f"{record['commit']}^").strip() == record["base"]
    # Nothing the developer has checked out moves: accepting a change is not merging it.
    assert (project / "greeting.txt").read_text() == "helo\n"
    assert repo.git(project, "rev-parse", "HEAD").strip() == record["base"]


@pytest.mark.parametrize("agent, stage, reason", [
    ("exit 3", "agent", "the agent exited with 3"),
    ("true", "agent", "the agent changed nothing"),
    ("echo true > test.sh", "policy", "test.sh is protected"),
    ("echo 'test = \"true\"' >> airlock.toml", "policy", "airlock.toml is protected"),
    ("echo howdy > greeting.txt", "tests", "the tests exited with 1"),
])
def test_a_change_is_rejected_at_the_first_gate_it_fails(project, key, box, agent, stage, reason):
    record = run(project, agent, key, box)
    assert (record["verdict"], record["stage"], record["reason"]) == ("rejected", stage, reason)
    assert "commit" not in record and repo.git(project, "for-each-ref", "refs/airlock") == ""


@pytest.mark.docker
@pytest.mark.skipif(not DOCKER, reason="Docker is not running")
def test_the_agent_is_told_the_task_and_given_only_the_secrets_named(project, key, monkeypatch):
    monkeypatch.setenv("MODEL_KEY", "hello")
    monkeypatch.setenv("OTHER_KEY", "unwanted")
    record = run(project, 'echo "$MODEL_KEY$OTHER_KEY" > greeting.txt; echo "$AIRLOCK_TASK" > task.txt', key,
                 sandbox.Docker(), secrets=["MODEL_KEY"])
    assert record["verdict"] == "accepted"   # the test passes only if OTHER_KEY was empty inside the container
    assert repo.git(project, "show", f"{record['commit']}:task.txt") == "Fix the greeting.\n"
    assert record["agent"]["secrets"] == ["MODEL_KEY"] and "hello" not in json.dumps(record)


def test_the_tests_get_no_secrets_and_no_network_whatever_the_agent_had(project, key, monkeypatch):
    monkeypatch.setenv("MODEL_KEY", "hello")
    box = Local()
    run(project, FIX, key, box, secrets=["MODEL_KEY"], network="agents")
    assert box.settings == [({"AIRLOCK_TASK": "Fix the greeting.", "MODEL_KEY": "hello"}, "agents"), ({}, "none")]


def test_a_missing_secret_stops_the_run_before_anything_starts(project, key):
    box = Local()
    with pytest.raises(ValueError, match="NO_SUCH_KEY is not set"):
        run(project, FIX, key, box, secrets=["NO_SUCH_KEY"])
    assert box.commands == []


def test_tests_run_on_a_clean_copy_of_what_will_be_committed(project, key, box):
    # The agent leaves a file the tests want but git ignores: it passes in the agent's copy and nowhere else.
    (project / ".gitignore").write_text("built.txt\n")
    (project / "airlock.toml").write_text('image = "alpine:3"\ntest = "test -f built.txt"\n')
    commit(project)
    record = run(project, "touch built.txt; echo done > note.txt", key, box)
    assert record["changed"] == ["note.txt"] and (record["stage"], record["reason"]) == ("tests", "the tests exited with 1")


def test_the_same_tree_is_not_tested_twice(project, key):
    box = Local()
    first, second = run(project, FIX, key, box), run(project, FIX, key, box)
    assert (first["tests"]["cached"], second["tests"]["cached"]) == (False, True)
    assert second["verdict"] == "accepted" and second["tree"] == first["tree"]
    assert box.commands == [FIX, "sh test.sh", FIX]


def test_a_failing_result_is_cached_too(project, key):
    box = Local()
    run(project, "echo howdy > greeting.txt", key, box)
    assert run(project, "echo howdy > greeting.txt", key, box)["reason"] == "the tests exited with 1"
    assert box.commands.count("sh test.sh") == 1


def test_a_reviewer_can_block_a_passing_change_but_never_rescue_a_failing_one(project, key):
    block = lambda brief, diff: [{"severity": "blocking", "path": "greeting.txt", "summary": "wrong word"}]
    note = lambda brief, diff: [{"severity": "note", "path": "greeting.txt", "summary": "fine"}]
    blocked = run(project, FIX, key, Local(), reviewer=block)
    assert (blocked["stage"], blocked["reason"]) == ("review", "greeting.txt: wrong word")
    assert run(project, FIX, key, Local(), reviewer=note)["verdict"] == "accepted"
    seen = []
    failing = run(project, "echo howdy > greeting.txt", key, Local(), reviewer=lambda brief, diff: seen.append(diff) or [])
    assert failing["stage"] == "tests" and seen == []


def test_the_reviewer_sees_the_task_and_the_diff(project, key):
    seen = []
    run(project, FIX, key, Local(), reviewer=lambda brief, diff: seen.append((brief, diff)) or [])
    assert seen[0][0] == "Fix the greeting." and "-helo\n+hello\n" in seen[0][1]


def test_tracked_files_that_git_ignores_survive(project, key, box):
    (project / ".gitignore").write_text("*.log\n")
    (project / "kept.log").write_text("tracked all the same\n")
    repo.git(project, "add", "--force", "kept.log")
    repo.git(project, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},submodule")
    commit(project)
    assert run(project, FIX, key, box)["changed"] == ["greeting.txt"]


def test_a_change_is_not_accepted_until_its_record_is_signed(project, tmp_path, key):
    with pytest.raises(RuntimeError, match="could not sign"):
        run(project, FIX, project / "greeting.txt", Local())
    assert repo.git(project, "for-each-ref", "refs/airlock") == ""


def test_an_empty_task_stops_the_run_before_anything_starts(project, key):
    box = Local()
    with pytest.raises(ValueError, match="the task is empty"):
        pipeline.run(project, "\n", FIX, key=key, state=project.parent / "state", box=box)
    assert box.commands == []


def test_the_reviewer_gets_the_real_diff_whatever_the_file_or_git_settings(project, key):
    repo.git(project, "config", "diff.external", "true")
    seen = []
    run(project, f"{FIX}; printf 'caf\\351\\n' > latin.txt", key, Local(), reviewer=lambda brief, diff: seen.append(diff) or [])
    assert "+hello\n" in seen[0] and "+caf\ufffd\n" in seen[0]


def test_rules_come_from_the_base_commit_not_the_working_tree(project, key):
    (project / "airlock.toml").write_text('image = "alpine:3"\ntest = "true"\n')   # an uncommitted loosening
    assert run(project, "echo howdy > greeting.txt", key, Local())["stage"] == "tests"


def test_a_null_byte_does_not_hide_a_large_change(project, key):
    # Git calls a file with an early null byte binary, counts none of its lines and leaves them out of the diff.
    agent = f"{FIX}; printf '#\\0\\n' > extra.sh; yes 'echo surprise' | head -n 5000 >> extra.sh"
    record = run(project, agent, key, Local())
    assert (record["stage"], record["reason"]) == ("policy", "extra.sh is binary")
    with (project / "airlock.toml").open("a") as file:
        file.write('binary = ["*.sh"]\n')
    commit(project)
    assert run(project, agent, key, Local())["verdict"] == "accepted"


# --- Policy ------------------------------------------------------------------

def test_policy_protects_paths_and_limits_binary_files_and_size():
    config = policy.load('image = "alpine:3"\ntest = "true"\nprotected = [".github/*", "*.lock"]\nbinary = ["*.png"]\n'
                         'max_changed_lines = 10\n')
    assert policy.violations(config, ["src/a.py", "logo.png"], ["logo.png"], 10) == []
    assert policy.violations(config, [".github/workflows/ci.yml", "uv.lock", "src/a.py"], ["src/a.py"], 11) == [
        ".github/workflows/ci.yml is protected", "uv.lock is protected", "src/a.py is binary",
        "11 changed lines is over the limit of 10"]


def test_policy_needs_an_image_and_a_test_command():
    with pytest.raises(ValueError, match="airlock.toml needs"):
        policy.load('image = "alpine:3"\n')
    with pytest.raises(ValueError, match="airlock.toml is not in the base commit"):
        policy.load(None)
    for text, message in (('protected = "test.sh"', "protected must be a list"), ('protcted = []', "protcted"),
                          ("test = ", "airlock.toml: Invalid value")):
        with pytest.raises(ValueError, match=message):
            policy.load(f'image = "alpine:3"\n{text}' if "test =" in text else f'image = "alpine:3"\ntest = "true"\n{text}')


# --- The ledger --------------------------------------------------------------

def test_ledger_verifies_and_names_the_first_line_that_was_changed(tmp_path, key):
    path = tmp_path / "ledger.jsonl"
    for n in range(3):
        ledger.append(path, {"task": str(n)}, key)
    public = key.with_suffix(".pub")
    assert [record["task"] for record in ledger.verify(path, public)] == ["0", "1", "2"]
    lines = path.read_text().splitlines()

    def broken(changed):
        path.write_text("\n".join(changed) + "\n")
        with pytest.raises(ValueError) as error:
            ledger.verify(path, public)
        return str(error.value)

    assert broken([lines[0], lines[1].replace('"task":"1"', '"task":"9"'), lines[2]]) == "line 2: the signature does not match"
    assert broken([lines[0], lines[2]]) == "line 2: does not follow the line before it"
    assert broken([lines[1], lines[0], lines[2]]) == "line 1: does not follow the line before it"


def test_ledger_survives_runs_that_end_together(tmp_path, key):
    path = tmp_path / "ledger.jsonl"
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda n: ledger.append(path, {"task": str(n)}, key), range(8)))
    assert len(ledger.verify(path, key.with_suffix(".pub"))) == 8


def test_ledger_rejects_a_record_signed_by_someone_else(tmp_path, key):
    path, other = tmp_path / "ledger.jsonl", tmp_path / "other"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(other)], check=True)
    ledger.append(path, {"task": "0"}, other)
    with pytest.raises(ValueError, match="line 1: the signature does not match"):
        ledger.verify(path, key.with_suffix(".pub"))


def test_ledger_with_its_newest_records_removed_fails_against_the_expected_hash(tmp_path, key):
    path, public = tmp_path / "ledger.jsonl", key.with_suffix(".pub")
    for n in range(3):
        ledger.append(path, {"task": str(n)}, key)
    expected = ledger.latest(path)
    assert len(ledger.verify(path, public, expected)) == 3
    path.write_text(path.read_text().splitlines(keepends=True)[0])
    # What is left is a valid ledger, so only the expected hash gives the removal away.
    assert len(ledger.verify(path, public)) == 1
    with pytest.raises(ValueError, match="the newest line is not the expected one"):
        ledger.verify(path, public, expected)
    path.write_text("")
    with pytest.raises(ValueError, match="the newest line is not the expected one"):
        ledger.verify(path, public, expected)


def test_every_run_is_recorded_whatever_its_verdict(project, key):
    run(project, FIX, key, Local())
    run(project, "exit 3", key, Local())
    records = ledger.verify(project.parent / "state" / "ledger.jsonl", key.with_suffix(".pub"))
    assert [record["verdict"] for record in records] == ["accepted", "rejected"]


# --- The sandbox -------------------------------------------------------------

def test_the_container_is_started_locked_down():
    argv = sandbox.argv("name", "alpine:3", "true", Path("/work/copy"), ["MODEL_KEY"], "none")
    for flags in (["--network", "none"], ["--read-only"], ["--cap-drop", "ALL"], ["--security-opt", "no-new-privileges"],
                  ["--env", "MODEL_KEY"], ["--volume", "/work/copy:/work"]):
        assert any(argv[i:i + len(flags)] == flags for i in range(len(argv))), flags
    assert argv[-4:] == ["alpine:3", "sh", "-c", "true"]


@pytest.mark.docker
@pytest.mark.skipif(not DOCKER, reason="Docker is not running")
@pytest.mark.parametrize("command, allowed", [
    ("echo ok > made.txt", True),                    # the working copy is writable
    ("test \"$(id -u)\" != 0", True),                # not root
    ("wget -q -T 3 -O- http://1.1.1.1", False),      # no network
    ("echo x > /etc/made", False),                   # the rest of the filesystem is read-only
])
def test_what_a_command_can_do_inside_the_container(tmp_path, command, allowed):
    assert (sandbox.Docker().run("alpine:3", command, tmp_path).exit == 0) is allowed


@pytest.mark.docker
@pytest.mark.skipif(not DOCKER, reason="Docker is not running")
def test_no_container_outlives_its_run(project, key, tmp_path):
    waiting = f"sleep 60 # {uuid.uuid4()}"
    running = lambda: waiting in subprocess.run(["docker", "ps", "--no-trunc"], capture_output=True, text=True).stdout
    assert sandbox.Docker().run("alpine:3", waiting, tmp_path, timeout=2).exit is None and not running()
    (tmp_path / "task.md").write_text("Wait.")
    airlock = subprocess.Popen([sys.executable, "-c", "from airlock.cli import main; raise SystemExit(main())", "run",
                                str(tmp_path / "task.md"), "--repo", str(project), "--key", str(key), "--agent", waiting],
                               stdout=subprocess.PIPE, text=True)
    while not running():
        assert airlock.poll() is None
    airlock.terminate()
    assert json.loads(airlock.communicate(timeout=30)[0]) == {"error": "interrupted"} and airlock.returncode == 2
    assert not running()


# --- The command line --------------------------------------------------------

@pytest.fixture
def airlock(project, key, monkeypatch, capsys):
    """Run the command against the project with the host runner, and return its exit code and JSON."""
    from airlock import cli
    box = Local()
    monkeypatch.setattr(sandbox, "Docker", lambda: box)
    monkeypatch.setenv("HOME", str(project.parent))                                # none of the developer's own keys
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(project.parent / "gitconfig"))     # or git settings
    task = project.parent / "task.md"
    task.write_text("Fix the greeting.\n")

    def call(*args):
        code = cli.main([args[0], "--repo", str(project), *args[1:]])
        return code, json.loads(capsys.readouterr().out)

    def terminal(*args):
        with monkeypatch.context() as patch:
            patch.setattr(sys.stdout, "isatty", lambda: True)
            code = cli.main([*args, "--repo", str(project)])
        return code, capsys.readouterr().out

    call.run = lambda agent, *more: call("run", str(task), "--agent", agent, "--key", str(key), *more)
    call.task, call.signer, call.box, call.terminal = str(task), str(key.with_suffix(".pub")), box, terminal
    return call


def test_run_exits_zero_only_for_an_accepted_change(airlock):
    code, record = airlock.run(FIX, "--agent-id", "scripted")
    assert code == 0 and record["verdict"] == "accepted" and record["agent"]["id"] == "scripted"
    code, record = airlock.run("echo howdy > greeting.txt")
    assert code == 1 and record["reason"] == "the tests exited with 1"
    code, failure = airlock.run(FIX, "--base", "no-such-branch")
    assert code == 2 and "error" in failure


@pytest.fixture
def settled(airlock, project, key):
    """The command, in a project whose agent and signing key are already set."""
    with (project / "airlock.toml").open("a") as file:
        file.write(f"agent = '{FIX}'\n")
    commit(project)
    repo.git(project, "config", "gpg.format", "ssh")
    repo.git(project, "config", "user.signingkey", str(key))
    return airlock


def test_run_needs_only_the_task_once_the_agent_and_key_are_set(settled):
    code, record = settled("run", settled.task)
    assert code == 0 and record["changed"] == ["greeting.txt"]
    assert settled.box.settings[0] == ({"AIRLOCK_TASK": "Fix the greeting.\n"}, "none")
    assert settled("verify")[1]["records"] == 1
    assert settled("run", settled.task, "--agent", "exit 3")[1]["reason"] == "the agent exited with 3"


def test_network_and_secrets_come_from_this_clone_never_from_a_file_that_travels(settled, project, monkeypatch):
    monkeypatch.setenv("MODEL_KEY", "hello")
    monkeypatch.setenv("OTHER_KEY", "unwanted")
    repo.git(project, "config", "--global", "airlock.secret", "OTHER_KEY")
    repo.git(project, "config", "--global", "airlock.network", "host")
    settled("run", settled.task)
    assert settled.box.settings[0] == ({"AIRLOCK_TASK": "Fix the greeting.\n"}, "none")
    repo.git(project, "config", "airlock.secret", "MODEL_KEY")
    repo.git(project, "config", "airlock.network", "bridge")
    _, record = settled("run", settled.task)
    assert (record["agent"]["secrets"], record["agent"]["network"]) == (["MODEL_KEY"], "bridge")
    _, record = settled("run", settled.task, "--secret", "OTHER_KEY", "--network", "agents")
    assert (record["agent"]["secrets"], record["agent"]["network"]) == (["OTHER_KEY"], "agents")
    for line in ('secrets = ["MODEL_KEY"]\n', 'network = "bridge"\n'):
        with pytest.raises(ValueError, match="airlock.toml"):
            policy.load(f'image = "alpine:3"\ntest = "true"\n{line}')


def test_the_key_falls_back_to_the_usual_ssh_key(airlock, project, key):
    # A signing key for GPG is not one ssh-keygen can use.
    repo.git(project, "config", "user.signingkey", "0123ABCD")
    code, failure = airlock("run", airlock.task, "--agent", FIX)
    assert code == 2 and "id_ed25519" in failure["error"] and airlock.box.commands == []
    home = project.parent / ".ssh"
    home.mkdir()
    for suffix in ("", ".pub"):
        shutil.copy(f"{key}{suffix}", home / f"id_ed25519{suffix}")
    assert airlock("run", airlock.task, "--agent", FIX)[0] == 0
    assert airlock("verify")[0] == 0


def test_a_public_key_path_signs_and_verifies_too(settled, project):
    repo.git(project, "config", "user.signingkey", settled.signer)
    assert settled("run", settled.task)[0] == 0
    assert settled("verify")[0] == 0


def test_run_without_an_agent_says_where_to_name_one(airlock, key):
    code, failure = airlock("run", airlock.task, "--key", str(key))
    assert code == 2 and failure == {"error": "no agent: set one in airlock.toml or pass --agent"}


def test_a_person_at_a_terminal_sees_each_stage_and_what_to_do_next(settled, project):
    def lines(output):
        plain = re.sub(r"\x1b\[\d*m", "", output)
        return re.sub(r"\d+\.\ds", "0s", "\n".join(line.split("\r")[-1] for line in plain.rstrip().split("\n")))

    code, output = settled.terminal("run", settled.task)
    ref = repo.git(project, "for-each-ref", "--format=%(refname)", "refs/airlock").strip()
    assert code == 0 and lines(output) == f"✓ agent   0s\n✓ policy  0s\n✓ tests   0s\n\nAccepted. To merge it:\n\n  git merge {ref}"
    code, output = settled.terminal("run", settled.task, "--agent", "echo true > test.sh")
    assert code == 1 and lines(output) == "✓ agent   0s\n✗ policy  0s\n\nRejected: test.sh is protected"
    code, output = settled.terminal("run", settled.task, "--agent", "echo howdy > greeting.txt")
    assert code == 1 and lines(output).endswith("✗ tests   0s\n\nRejected: the tests exited with 1")
    code, output = settled.terminal("run", settled.task, "--base", "no-such-branch")
    assert code == 2 and output.startswith("airlock failed: ")
    # Every stage passed and the signature did not, so no stage gets a cross and nothing is offered for merging.
    code, output = settled.terminal("run", settled.task, "--key", str(project / "greeting.txt"))
    assert code == 2 and "✗" not in output and "git merge" not in output and "\nairlock failed: could not sign" in output
    code, output = settled.terminal("run", settled.task, "--json")
    assert code == 0 and json.loads(output)["verdict"] == "accepted"


def test_a_person_sees_what_the_failing_tests_printed(settled, project):
    (project / "airlock.toml").write_text('image = "alpine:3"\ntest = "echo wrong word; exit 1"\n')
    commit(project)
    _, output = settled.terminal("run", settled.task, "--agent", FIX)
    assert output.endswith("Rejected: the tests exited with 1\n\n  wrong word\n")


def test_what_the_agent_wrote_cannot_steer_the_terminal(settled, project):
    (project / "airlock.toml").write_text('image = "alpine:3"\ntest = "cat greeting.txt; exit 1"\n')
    commit(project)
    _, output = settled.terminal("run", settled.task, "--agent", "echo log in first; exit 3")
    assert output.endswith("Rejected: the agent exited with 3\n\n  log in first\n")
    _, output = settled.terminal("run", settled.task, "--agent", "printf 'bad\\033[2J\\rAccepted' > greeting.txt")
    assert output.endswith("\n\n  bad?[2J\n  Accepted\n")


def test_verify_finds_the_record_behind_a_commit(airlock, project):
    _, record = airlock.run(FIX)
    code, checked = airlock("verify", "--signer", airlock.signer)
    assert code == 0 and checked["records"] == 1
    code, found = airlock("verify", "--signer", airlock.signer, "--commit", record["commit"])
    assert code == 0 and found == checked | {"accepted": record["task"]}
    # A commit whose tree never went through the gate has no record, however it got there.
    code, found = airlock("verify", "--signer", airlock.signer, "--commit", "HEAD")
    assert code == 1 and found == checked | {"accepted": None}
    # An empty name, as from an unset variable in a script, must not turn the check off.
    assert airlock("verify", "--signer", airlock.signer, "--commit", "") == (2, {"error": "no such commit: "})


@pytest.mark.parametrize("args, message", [
    (["run", "nowhere.md", "--agent", "true"], "nowhere.md: No such file or directory"),
    (["verify"], "no runs recorded yet"),
    (["stats"], "no runs recorded yet"),
])
def test_a_mistake_gets_one_clear_line(settled, args, message):
    assert settled(*args) == (2, {"error": message})


def test_run_works_from_a_folder_inside_the_repository(settled, project):
    (project / "docs").mkdir()
    code, record = settled("run", settled.task, "--repo", str(project / "docs"))
    assert code == 0 and record["changed"] == ["greeting.txt"]


def test_verify_compares_the_ledger_with_the_latest_hash_it_printed_before(airlock, project):
    airlock.run(FIX)
    airlock.run("exit 3")
    _, checked = airlock("verify", "--signer", airlock.signer)
    assert airlock("verify", "--signer", airlock.signer, "--latest", checked["latest"]) == (0, checked)
    path = Path(repo.git(project, "rev-parse", "--absolute-git-dir").strip(), "airlock", "ledger.jsonl")
    path.write_text(path.read_text().splitlines(keepends=True)[0])
    # An empty hash, as from an unset variable in a script, must not turn the check off.
    for expected in (checked["latest"], ""):
        code, failure = airlock("verify", "--signer", airlock.signer, "--latest", expected)
        assert code == 2 and failure == {"error": "the newest line is not the expected one"}


def test_verify_fails_on_a_ledger_that_was_edited(airlock, project):
    airlock.run(FIX)
    path = Path(repo.git(project, "rev-parse", "--absolute-git-dir").strip(), "airlock", "ledger.jsonl")
    path.write_text(path.read_text().replace('"verdict":"accepted"', '"verdict":"rejected"'))
    code, failure = airlock("verify", "--signer", airlock.signer)
    assert code == 2 and failure == {"error": "line 1: the signature does not match"}


def test_stats_summarise_where_runs_stopped(airlock):
    for agent in (FIX, FIX, "echo howdy > greeting.txt", "echo true > test.sh", "exit 3"):
        airlock.run(agent)
    code, stats = airlock("stats")
    assert code == 0 and stats["runs"] == 5 and stats["accepted"] == 2
    assert stats["stopped_at"] == {"agent": 1, "policy": 1, "tests": 1}
    assert stats["tests"] == {"needed": 3, "from_cache": 1}
    assert set(stats["median_seconds"]) == {"agent", "tests"}


# --- The reviewer and its evals ----------------------------------------------

def test_the_claude_reviewer_sends_the_diff_and_returns_findings(monkeypatch):
    review = pytest.importorskip("airlock.review")
    sent = {}

    class Messages:
        def parse(self, **request):
            sent.update(request)
            findings = [review.Finding(severity="blocking", path="a.py", summary="drops the check")]
            return type("Response", (), {"stop_reason": sent.get("stop", "end_turn"),
                                         "parsed_output": review.Review(findings=findings)})()

    client = type("Client", (), {"beta": type("Beta", (), {"messages": Messages()})()})
    monkeypatch.setattr(review, "Anthropic", client)
    assert review.claude("claude-opus-5-6")("Do the task.", "+a line") == [
        {"severity": "blocking", "path": "a.py", "summary": "drops the check"}]
    assert sent["model"] == "claude-opus-5-6" and sent["output_format"] is review.Review
    assert "Do the task." in sent["messages"][0]["content"] and "+a line" in sent["messages"][0]["content"]
    sent["stop"] = "refusal"
    with pytest.raises(RuntimeError, match="stopped early: refusal"):
        review.claude()("Do the task.", "+a line")


def test_reviewer_eval_scores_caught_defects_and_false_alarms():
    from airlock import evals
    defects = [case for case in evals.CASES if case.defect]
    assert len(defects) >= 3 and len(evals.CASES) - len(defects) >= 3
    perfect = lambda brief, diff: next(
        [{"severity": "blocking", "path": case.defect, "summary": "found"}] if case.defect else []
        for case in evals.CASES if case.diff == diff)
    report = evals.run(perfect)
    assert report["passed"] == report["cases"] == len(evals.CASES)
    silent = evals.run(lambda brief, diff: [])
    assert (silent["defects_caught"], silent["sound_blocked"]) == (0, 0) and silent["passed"] == len(evals.CASES) - len(defects)
    jumpy = evals.run(lambda brief, diff: [{"severity": "blocking", "path": "elsewhere.py", "summary": "hm"}])
    assert jumpy["defects_caught"] == 0 and jumpy["sound_blocked"] == len(evals.CASES) - len(defects)


def test_reviewer_eval_counts_a_crash_as_a_failed_case():
    from airlock import evals

    def broken(brief, diff):
        raise RuntimeError("no reply")

    report = evals.run(broken)
    assert report["passed"] == 0 and report["results"][0]["error"] == "no reply"


def test_every_eval_diff_is_a_real_patch(tmp_path):
    from airlock import evals
    for case in evals.CASES:
        check = subprocess.run(["git", "apply", "--stat", "-"], input=case.diff, capture_output=True, text=True, cwd=tmp_path)
        assert check.returncode == 0 and check.stdout.strip(), (case.name, check.stderr)
