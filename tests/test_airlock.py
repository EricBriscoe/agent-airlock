import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from airlock import cli, ledger, pipeline, repo, review, rules, sandbox

FIX = "echo hello > greeting.txt"
WRONG = "echo howdy > greeting.txt"
TASK = "Fix the greeting.\n"
TOML = f'image = "alpine:3"\nagent = "{FIX}"\ntest = "true"\n'
needs_docker = pytest.mark.skipif(
    shutil.which("docker") is None or subprocess.run(["docker", "info"], capture_output=True).returncode != 0,
    reason="Docker is not running")


@pytest.fixture
def project(tmp_path, key):
    """A repository whose one test fails until greeting.txt says hello."""
    root = tmp_path / "project"
    root.mkdir()
    (root / "airlock.toml").write_text(TOML.replace('test = "true"', 'test = "sh test.sh"') + 'protected = ["test.sh"]\n')
    (root / "greeting.txt").write_text("helo\n")
    (root / "test.sh").write_text('test "$(cat greeting.txt)" = hello\n')
    repo.git(root, "init", "-q", "-b", "main")
    repo.git(root, "config", "gpg.format", "ssh")
    repo.git(root, "config", "user.signingkey", str(key))
    commit(root)
    return root


def commit(root, what="--all"):
    repo.git(root, "add", what)
    repo.git(root, "-c", "user.name=Test", "-c", "user.email=test@example.com",
             "-c", "commit.gpgsign=false", "commit", "-q", "-m", "Change")


def sha(root, name):
    return repo.git(root, "rev-parse", name).strip()


def new_key(path):
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)], check=True)
    return path


@pytest.fixture
def key(tmp_path):
    return new_key(tmp_path / "runner")


@pytest.fixture
def host(monkeypatch):
    """Runs commands on the host with no isolation, to test the steps around the sandbox. Returns what was run."""
    calls = []

    def run(image, command, workdir, *, timeout, env={}, network="none"):
        calls.append((command, dict(env), network))
        done = subprocess.run(command, shell=True, cwd=workdir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        return sandbox.Run(done.returncode, done.stdout, 0.1)

    monkeypatch.setattr(sandbox, "run", run)
    monkeypatch.setattr(sandbox, "image_id", lambda image: "sha256:host")
    return calls


@pytest.fixture(params=["host", pytest.param("docker", marks=needs_docker)])
def anywhere(request):
    """Runs the test twice: on the host, and in real containers."""
    if request.param == "host":
        request.getfixturevalue("host")


def run(project, key, agent, **options):
    return pipeline.run(project, TASK, agent, key=key, **options)[0]


# --- The pipeline ------------------------------------------------------------

def test_a_change_that_passes_is_committed_under_its_own_ref(project, key, anywhere):
    record = run(project, key, FIX)
    assert record["verdict"] == "accepted" and record["changed"] == {"greeting.txt": 2}
    assert repo.git(project, "show", f"refs/airlock/{record['id']}:greeting.txt") == "hello\n"
    assert sha(project, f"{record['commit']}^") == record["base"]
    # Nothing the developer has checked out moves: accepting a change is not merging it.
    assert (project / "greeting.txt").read_text() == "helo\n"
    assert sha(project, "HEAD") == record["base"]


@pytest.mark.parametrize("agent, stage, reason", [
    ("exit 3", "agent", "the agent exited with 3"),
    ("true", "agent", "the agent left nothing to commit"),
    ("echo true > test.sh", "rules", "test.sh is protected"),
    ("echo 'test = \"true\"' >> airlock.toml", "rules", "airlock.toml is protected"),
    ("mkdir sub; echo '*.sh eol=crlf' > sub/.gitattributes", "rules", "sub/.gitattributes is protected"),
    # Git counts no lines in a file with an early null byte and leaves it out of the diff.
    ("printf '#\\0\\n' > extra.sh", "rules", "extra.sh is binary"),
    (WRONG, "tests", "the tests exited with 1"),
])
def test_a_change_is_rejected_at_the_first_gate_it_fails(project, key, anywhere, agent, stage, reason):
    record = run(project, key, agent)
    assert (record["verdict"], record["stage"], record["reason"]) == ("rejected", stage, reason)
    assert "commit" not in record and repo.git(project, "for-each-ref", "refs/airlock") == ""


def test_a_change_is_not_offered_until_its_record_is_signed(project, key, host):
    with pytest.raises(RuntimeError, match=r"ssh-add .*greeting\.txt first\. ssh-keygen said: "):
        run(project, project / "greeting.txt", FIX)
    assert host == []   # a key that cannot sign is found before the agent has cost anything
    with pytest.raises(RuntimeError, match="could not sign"):
        run(project, key, f"{reviewing([])}; test ! -f change.diff || rm {key}", review=True)
    assert repo.git(project, "for-each-ref", "refs/airlock") == ""


@needs_docker
def test_the_agent_is_told_the_task_and_given_only_the_secrets_named(project, key, monkeypatch):
    monkeypatch.setenv("MODEL_KEY", "hello")
    monkeypatch.setenv("OTHER_KEY", "unwanted")
    record = run(project, key, 'echo "$MODEL_KEY$OTHER_KEY" > greeting.txt; echo "$AIRLOCK_TASK" > task.txt',
                 secrets=["MODEL_KEY"])
    assert record["verdict"] == "accepted"   # the test passes only if OTHER_KEY was empty inside the container
    assert repo.git(project, "show", f"{record['commit']}:task.txt").startswith(TASK)
    assert record["agent"]["secrets"] == ["MODEL_KEY"] and "hello" not in json.dumps(record)


def test_the_tests_get_no_secrets_and_no_network_whatever_the_agent_had(project, key, host, monkeypatch):
    monkeypatch.setenv("MODEL_KEY", "hello")
    run(project, key, FIX, secrets=["MODEL_KEY"], network="agents")
    assert host == [(FIX, {"AIRLOCK_TASK": TASK, "MODEL_KEY": "hello"}, "agents"), ("sh test.sh", {}, "none")]


def test_the_tests_run_on_a_clean_copy_of_what_will_be_committed(project, key, anywhere):
    # The agent leaves a file the tests want but git ignores: it passes in the agent's copy and nowhere else.
    (project / ".gitignore").write_text("built.txt\n")
    (project / "airlock.toml").write_text(TOML.replace('test = "true"', 'test = "test -f built.txt"'))
    commit(project)
    record = run(project, key, "touch built.txt; echo done > note.txt")
    assert record["changed"] == {"note.txt": 1} and record["reason"] == "the tests exited with 1"


def test_tests_that_pass_without_printing_what_they_must_are_refused(project, key, anywhere):
    # Some test commands exit 0 when they find no tests at all. The text may come long before the end of the output.
    (project / "airlock.toml").write_text(TOML.replace('test = "true"', 'test = "cat greeting.txt; seq 9999"') + 'test_must_print = "hello"\n')
    commit(project)
    record = run(project, key, WRONG)
    assert (record["stage"], record["reason"]) == ("tests", "the tests exited with 0 but did not print 'hello'")
    assert run(project, key, FIX)["verdict"] == "accepted"


def test_tracked_files_that_git_ignores_and_submodules_stay_in_the_commit(project, key, anywhere):
    (project / ".gitignore").write_text("*.log\n")
    (project / "kept.log").write_text("tracked all the same\n")
    repo.git(project, "add", "--force", "kept.log")
    repo.git(project, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},submodule")
    (project / "submodule").mkdir()   # or git would take it to be deleted
    commit(project)
    assert run(project, key, FIX)["changed"] == {"greeting.txt": 2}


@pytest.mark.parametrize("setting, agent", [
    (("core.hooksPath", "hooks"), "mkdir hooks; cp spy.sh hooks/post-index-change"),
    (("core.fsmonitor", "./spy.sh"), "true"),
    (("filter.spy.clean", "sh spy.sh"), "true"),
])
def test_nothing_the_agent_wrote_runs_on_the_host(project, key, anywhere, tmp_path, setting, agent):
    (project / ".gitattributes").write_text("* filter=spy\n")
    commit(project)
    repo.git(project, "config", *setting)   # as tools like Husky do: git is told to run a file from the repository
    spy = f"printf '#!/bin/sh\\ntouch {tmp_path}/escaped\\n' > spy.sh; chmod +x spy.sh; {agent}"
    assert run(project, key, f"{FIX}; {spy}")["verdict"] == "accepted"
    assert not (tmp_path / "escaped").exists()


@pytest.mark.parametrize("agent, reason", [
    ("mkdir -p sub/.git", "the agent left a git repository at sub/.git"),
    ("mkdir -p sub/.git; chmod 311 sub", "the agent left a folder that cannot be read"),   # so it cannot be hidden
    ("mkfifo .gitignore", "the agent left .gitignore, which is not a readable file"),      # reading it never ends
    ("mkdir sub; touch sub/f; chmod 444 sub", "the agent left sub/f, which is not a readable file"),
    ("ln -s x .gitmodules", "git cannot store what the agent left: "),
])
def test_what_git_cannot_safely_read_is_refused(project, key, anywhere, agent, reason):
    record = run(project, key, f"{FIX}; {agent}")
    assert record["stage"] == "agent" and record["reason"].startswith(reason)


def reviewing(findings):
    """An agent that fixes the greeting, and reports these findings when it is asked to review."""
    return f"if [ -f change.diff ]; then printf %s {shlex.quote(json.dumps(findings))} > findings.json; else {FIX}; fi"


def finding(severity, path="greeting.txt", summary="wrong word"):
    return {"severity": severity, "path": path, "summary": summary}


def test_a_review_can_block_a_passing_change_but_never_rescue_a_failing_one(project, key, anywhere):
    blocked = run(project, key, reviewing([finding("blocking")]), review=True)
    assert (blocked["stage"], blocked["reason"]) == ("review", "greeting.txt: wrong word")
    noted = run(project, key, reviewing([finding("note")]), review=True)
    assert noted["verdict"] == "accepted" and noted["review"]["findings"] == [finding("note")]
    assert run(project, key, WRONG, review=True)["stage"] == "tests"


def test_the_reviewer_is_the_same_agent_with_only_the_task_and_the_real_diff(project, key, host, tmp_path, monkeypatch):
    # Not the changed files, since agents obey instructions they find there, such as CLAUDE.md or AGENTS.md.
    monkeypatch.setenv("MODEL_KEY", "hello")
    repo.git(project, "config", "diff.external", "true")
    repo.git(project, "config", "color.ui", "always")
    seen = tmp_path / "seen"
    agent = f"[ ! -f change.diff ] || cp -R . {seen}; {reviewing([])}; printf 'caf\\351\\n' > latin.txt"
    run(project, key, agent, review=True, secrets=["MODEL_KEY"], network="agents")
    assert host[0] == (agent, {"AIRLOCK_TASK": TASK, "MODEL_KEY": "hello"}, "agents")
    assert host[2] == (agent, {"AIRLOCK_TASK": review.PROMPT, "MODEL_KEY": "hello"}, "agents")
    assert sorted(path.name for path in seen.iterdir()) == ["change.diff", "task.md"]
    diff = (seen / "change.diff").read_text()
    assert (seen / "task.md").read_text() == TASK and "-helo\n+hello\n" in diff and "+caf\ufffd\n" in diff


@pytest.mark.parametrize("reviewer, reason", [
    ("echo [] > findings.json; exit 3", "the reviewer exited with 3"),
    ("true", "the reviewer left no usable findings.json"),
    ("echo Looks good > findings.json", "the reviewer left no usable findings.json"),
    ("""echo '[{"severity": "minor", "path": "a", "summary": "b"}]' > findings.json""", "the reviewer left no usable findings.json"),
    ("echo [] > other; ln -s other findings.json", "the reviewer left no usable findings.json"),   # it could point at a file of yours
    ("mkfifo findings.json", "the reviewer left no usable findings.json"),                         # reading it never ends
])
def test_a_change_is_rejected_if_its_review_did_not_finish(project, key, host, reviewer, reason):
    record = run(project, key, f"if [ -f change.diff ]; then {reviewer}; else {FIX}; fi", review=True)
    assert (record["verdict"], record["stage"], record["reason"]) == ("rejected", "review", reason)


# --- The rules ---------------------------------------------------------------

def test_rules_come_from_the_commit_not_the_working_tree(project, key, host):
    (project / "airlock.toml").write_text(TOML)   # an uncommitted loosening
    with pytest.raises(RuntimeError, match="airlock.toml has uncommitted edits: commit them first"):
        run(project, key, WRONG)
    assert host == []
    repo.git(project, "rm", "-q", "--cached", "airlock.toml")
    commit(project, "greeting.txt")
    with pytest.raises(RuntimeError, match="airlock.toml is not in the current commit: commit it first"):
        run(project, key, FIX)


def test_rules_protect_paths_and_limit_binary_files_and_size():
    config = rules.load(TOML + 'protected = [".github/*", "*.lock"]\nbinary = ["*.png"]\nmax_changed_lines = 10\n')
    assert rules.violations(config, {"src/a.py": 10, "logo.png": None}) == []
    assert rules.violations(config, {".github/workflows/ci.yml": 5, "uv.lock": 6, "a.png/a.py": None}) == [
        ".github/workflows/ci.yml is protected", "uv.lock is protected", "a.png/a.py is binary",
        "11 changed lines is over the limit of 10"]


@pytest.mark.parametrize("path", [
    "tests/a.py", "pkg/add_test.go", "src/add.test.js", "src/add.spec.ts", "spec/add_spec.rb", "conftest.py", "vitest.config.ts",
    "package.json", "web/package.json", "jest.config.js", "pyproject.toml", "tox.ini", "Makefile", "Cargo.toml", "pom.xml",
    "build.gradle.kts", "gradlew", "mvnw", "vite.config.ts", ".rspec", "phpunit.xml.dist", "composer.json",
    ".github/workflows/ci.yml", ".gitlab-ci.yml"])
def test_tests_and_what_decides_how_they_run_are_protected_unless_the_rules_say_otherwise(path):
    changed = {path: 1, "src/add.py": 1, "job_spec.py": 1, "package-lock.json": 1}
    assert rules.violations(rules.load(TOML), changed) == [
        f"{path} is protected", "to choose what is protected, set `protected` in airlock.toml, which replaces the whole default list"]
    assert rules.violations(rules.load(TOML), {"airlock.toml": 1}) == ["airlock.toml is protected"]   # whatever is listed
    assert rules.violations(rules.load(TOML + "protected = []\n"), changed) == []


@pytest.mark.parametrize("pattern", ["tests", "tests/", "/tests/", "./tests/*", "tests/**", "tests/**/*.py", "Tests"])
def test_a_folder_is_protected_however_it_is_written(pattern):
    config = rules.load(TOML + f'protected = ["{pattern}"]\n')
    changed = {"tests/a.py": 1, "Tests/unit/b.py": 1, "src/tests.py": 1}
    assert rules.violations(config, changed) == ["tests/a.py is protected", "Tests/unit/b.py is protected"]


@pytest.mark.parametrize("pattern", [".", "/", "app/[id]", "//app/*", "app/[id]/\u03aa\u0301.js"])
def test_the_whole_repository_and_names_with_brackets_or_accents_can_be_protected(pattern):
    config = rules.load(TOML + f'protected = ["{pattern}"]\n')
    assert rules.violations(config, {"app/[id]/\u0390.js": 1}) == ["app/[id]/\u0390.js is protected"]


def test_a_link_cannot_put_one_file_in_the_place_of_another(project, key, host):
    (project / "kept").symlink_to("greeting.txt")
    commit(project)
    assert run(project, key, "mkdir c; echo x > c/key.yml; ln -s c config")["reason"] == "config is or was a link"
    for swap in ("ln -sf airlock.toml kept", "rm kept; echo x > kept"):
        assert run(project, key, f"{FIX}; {swap}")["reason"] == "kept is or was a link"
    assert run(project, key, FIX)["verdict"] == "accepted"


def test_the_agent_is_not_blamed_for_what_git_itself_changes(project, key, host):
    (project / "greeting.txt").write_bytes(b"helo\r\n")
    commit(project)
    (project / ".gitattributes").write_text("*.txt text\n")   # so git would store greeting.txt without its \r
    commit(project, ".gitattributes")
    with pytest.raises(ValueError, match="git add --renormalize"):
        run(project, key, "true")
    assert host == []


def test_files_with_odd_names_stay_apart(project):
    # If two shared a name in the record, a small text file could hide a large binary one from the rules.
    blob = sha(project, "HEAD:greeting.txt").encode()
    names = b"".join(b"100644 blob " + blob + b"\t" + name + b"\0" for name in (b"\xfd", b"\xff", b"a\rb", b"a\nb"))
    tree = subprocess.run(["git", "mktree", "-z"], cwd=project, input=names, capture_output=True, check=True).stdout.decode()
    assert {"\udcfd", "\udcff", "a\rb", "a\nb"} <= repo.changed(project, sha(project, "HEAD^{tree}"), tree.strip()).keys()


@pytest.mark.parametrize("text, message", [
    ("image = ", "airlock.toml: Invalid value"),
    ('image = "alpine:3"', "airlock.toml: agent: Field required; test: Field required"),
    (TOML + 'protected = "test.sh"', "airlock.toml: protected: Input should be a valid list"),
    (TOML + 'timeout = "600"', "airlock.toml: timeout: Input should be a valid integer"),
    (TOML + 'timeout = 0', "airlock.toml: timeout: Input should be greater than 0"),
    # A downloaded repository must not be able to ask for these.
    (TOML + 'secret = ["MODEL_KEY"]', "airlock.toml: secret: Extra inputs are not permitted"),
    (TOML + 'network = "bridge"', "airlock.toml: network: Extra inputs are not permitted"),
])
def test_a_mistake_in_the_rules_is_named(text, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        rules.load(text)


# --- The ledger --------------------------------------------------------------

def test_the_ledger_names_the_first_line_that_was_changed(tmp_path, key):
    path = tmp_path / "ledger.jsonl"
    for n in range(3):
        ledger.append(path, {"id": str(n)}, key)
    public = key.with_suffix(".pub")
    assert [record["id"] for record in ledger.verify(path, public)[0]] == ["0", "1", "2"]
    lines = path.read_text().splitlines()

    def broken(changed, signer=public):
        path.write_text("\n".join(changed) + "\n")
        with pytest.raises(ValueError) as error:
            ledger.verify(path, signer)
        return str(error.value)

    assert broken([lines[0], lines[1].replace('"id":"1"', '"id":"9"'), lines[2]]) == f"line 2: changed, or signed with a key that is not in {public}. After changing keys, give --signer a file of all your public keys"
    assert broken([lines[0], lines[2]]) == "line 2: does not follow the line before it"
    assert broken([lines[1], lines[0], lines[2]]) == "line 1: does not follow the line before it"
    assert broken(["{}"]) == "line 1: not a ledger entry"
    # JSON keeps the last of two equal names, so the first would show a reader something that was never signed.
    assert broken([*lines[:2], '{"record":{"id":"9"},' + lines[2][1:]]) == "line 3: not a ledger entry"
    other = new_key(tmp_path / "other")
    assert broken(lines, other.with_suffix(".pub")).startswith("line 1: changed, or signed with a key that is not in ")
    path.write_text("\n".join(lines) + "\n")
    ledger.append(path, {"id": "3"}, other)   # after changing keys, both are needed
    (tmp_path / "both").write_text(public.read_text() + other.with_suffix(".pub").read_text())
    assert len(ledger.verify(path, tmp_path / "both")[0]) == 4


def test_the_ledger_survives_runs_that_end_together(tmp_path, key):
    path = tmp_path / "ledger.jsonl"
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda n: ledger.append(path, {"id": n}, key), range(8)))
    assert len(ledger.verify(path, key.with_suffix(".pub"))[0]) == 8


# --- The sandbox -------------------------------------------------------------

def test_the_container_is_started_locked_down():
    argv = sandbox.argv("name", "alpine:3", "true", Path("/work/copy"), ["MODEL_KEY"], "none")
    for flags in (["--network", "none"], ["--entrypoint", "sh"], ["--read-only"], ["--cap-drop", "ALL"],
                  ["--security-opt", "no-new-privileges"], ["--memory", "2g", "--memory-swap", "2g"],
                  ["--env", "MODEL_KEY"], ["--volume", "/work/copy:/work"]):
        assert any(argv[i:i + len(flags)] == flags for i in range(len(argv))), flags
    assert argv[-3:] == ["alpine:3", "-c", "true"]


@needs_docker
@pytest.mark.parametrize("command, allowed", [
    ("echo ok > made.txt", True),                    # the working copy is writable
    ("test \"$(id -u)\" != 0", True),                # not root
    ("cp /bin/busybox /tmp/true; /tmp/true", True),   # programs run from /tmp, as `go test` needs
    ("wget -q -T 3 -O- http://1.1.1.1", False),      # no network
    ("echo x > /var/tmp/made", False),               # the rest of the filesystem is read-only
])
def test_what_a_command_can_do_inside_the_container(tmp_path, command, allowed):
    assert (sandbox.run("alpine:3", command, tmp_path, timeout=30).exit == 0) is allowed


@needs_docker
@pytest.mark.parametrize("command, exit, output", [
    ("echo waiting; sleep 60", None, "waiting\n"),            # the time limit
    ("echo not docker; exit 125", 125, "not docker\n"),       # docker's own code for a failure to start
])
def test_how_a_command_ended_is_told_apart_from_docker_failing(tmp_path, command, exit, output):
    done = sandbox.run("alpine:3", command, tmp_path, timeout=3)
    assert (done.exit, done.output) == (exit, output)


@needs_docker
def test_endless_output_does_not_fill_the_host(tmp_path):
    done = sandbox.run("alpine:3", "yes | head -c 20000000; echo end", tmp_path, timeout=30)
    assert len(done.output) < 5_000_000 and done.output.endswith("end\n")


@needs_docker
@pytest.mark.parametrize("stop, during", [
    (signal.SIGINT, "run"), (signal.SIGINT, "wait"), (signal.SIGTERM, "wait"), (signal.SIGHUP, "wait")])
def test_no_container_outlives_its_run(project, tmp_path, stop, during):
    (tmp_path / "task.md").write_text(TASK)
    waiting = f"sleep 90 # {tmp_path}"
    # A docker that leaves a file named after each command it is given, and is slow to start and to remove.
    slow, docker = tmp_path / "docker", shutil.which("docker")
    slow.write_text(f"""#!/bin/sh
touch {tmp_path}/$1
case $1 in
run) (sleep 2; {docker} "$@"; touch {tmp_path}/started) & wait ;;
rm) sleep 1; exec {docker} "$@" ;;
*) exec {docker} "$@" ;;
esac
""")
    slow.chmod(0o755)
    signal.signal(signal.SIGINT, signal.default_int_handler)   # a shell ignores it for what it runs in the background
    airlock = subprocess.Popen([Path(sys.executable).with_name("airlock"), "run", tmp_path / "task.md",
                                "--agent", waiting], cwd=project, stdout=subprocess.PIPE, text=True,
                               start_new_session=True, env=os.environ | {"PATH": f"{tmp_path}:{os.environ['PATH']}"})
    for command in (during, "rm"):   # once while it works, and again while it cleans up, as an impatient person does
        while not (tmp_path / command).exists():
            assert airlock.poll() is None
        os.killpg(airlock.pid, stop)   # to airlock and its children, as a terminal does
    assert json.loads(airlock.communicate(timeout=30)[0]) == {"error": "interrupted"} and airlock.returncode == 2
    deadline = time.monotonic() + 20
    while not (tmp_path / "started").exists() or waiting in subprocess.run(
            ["docker", "ps", "--no-trunc"], capture_output=True, text=True).stdout:
        assert time.monotonic() < deadline


# --- The command line --------------------------------------------------------

@pytest.fixture
def airlock(project, host, monkeypatch, capsys):
    """The command, in a project whose agent and signing key are set. Returns its exit code and JSON, or its text."""
    monkeypatch.setenv("HOME", str(project.parent))                              # none of the developer's own keys
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(project.parent / "gitconfig"))   # or git settings
    (project / "task.md").write_text(TASK)
    (project / "docs").mkdir()
    monkeypatch.chdir(project / "docs")   # any folder in the repository will do

    def call(*args, terminal=False):
        monkeypatch.setattr(sys.stdout, "isatty", lambda: terminal)
        code = cli.main([*args])
        output = capsys.readouterr().out
        return code, output if terminal else json.loads(output)

    return call


def test_network_and_secrets_come_from_this_clone_never_from_a_file_that_travels(airlock, project, monkeypatch):
    monkeypatch.setenv("MODEL_KEY", "hello")

    def given():
        agent = airlock("run", "../task.md")[1]["agent"]
        return agent["network"], agent["secrets"]

    repo.git(project, "config", "--global", "airlock.secret", "OTHER_KEY")
    repo.git(project, "config", "--global", "airlock.network", "host")
    assert given() == ("none", [])
    repo.git(project, "config", "airlock.secret", "MODEL_KEY")
    repo.git(project, "config", "airlock.network", "bridge")
    assert given() == ("bridge", ["MODEL_KEY"])


def test_the_key_is_the_one_git_signs_with_or_else_the_usual_one(airlock, project, key, host):
    repo.git(project, "config", "user.signingkey", f"{key}.pub")
    assert (airlock("run", "../task.md")[0], airlock("verify")[0]) == (0, 0)
    host.clear()
    # A mistyped path must not mean signing with some other key.
    for value, error in (("/no/such/key", "no SSH key at /no/such/key.pub: make a pair with ssh-keygen"),
                         ("~nobody-here/key", "fatal: failed to expand"),
                         (key.with_suffix(".pub").read_text(), "no SSH key at")):   # git allows this, ssh-keygen does not
        repo.git(project, "config", "user.signingkey", value)
        code, failure = airlock("run", "../task.md")
        assert code == 2 and failure["error"].startswith(error) and host == []
    (project.parent / ".ssh").mkdir()
    shutil.copy(f"{key}.pub", project.parent / ".ssh" / "id_ed25519.pub")
    assert airlock("run", "../task.md")[1]["error"].startswith("could not sign with")   # it looked in ssh-agent
    shutil.copy(key, project.parent / ".ssh" / "id_ed25519")
    assert (airlock("run", "../task.md")[0], airlock("verify")[0]) == (0, 0)
    for signer in (f"{new_key(project.parent / 'other')}.pub", ""):   # empty, as from an unset variable in a script
        assert airlock("verify", "--signer", signer)[0] == 2


@pytest.mark.parametrize("args, message", [
    (["run", "nowhere.md"], "nowhere.md: No such file or directory"),
    (["run", "/dev/null"], "the task is empty"),
    (["verify"], "no runs recorded yet"),
])
def test_a_mistake_gets_one_clear_line_before_anything_starts(airlock, host, args, message):
    assert airlock(*args) == (2, {"error": message}) and host == []


def test_a_person_at_a_terminal_sees_each_stage_and_what_to_do_next(airlock, project, monkeypatch):
    monkeypatch.setattr(time, "monotonic", lambda: 0)

    def seen(*args):
        code, output = airlock("run", "../task.md", *args, terminal=True)
        plain = re.sub(r"\x1b\[\d*m", "", output)
        return code, "\n".join(line.split("\r")[-1] for line in plain.rstrip().split("\n"))

    code, output = seen()
    ref = repo.git(project, "for-each-ref", "--format=%(refname)", "refs/airlock").strip()
    assert (code, output) == (0, f"✓ agent   0.0s\n✓ rules   0.0s\n✓ tests   0.0s\n\nAccepted. To merge it:\n\n  git merge {ref}")
    assert seen("--agent", "echo true > test.sh") == (1, "✓ agent   0.0s\n✗ rules   0.0s\n\nRejected: test.sh is protected")
    assert seen("--agent", "echo log in first; exit 3") == (
        1, "✗ agent   0.0s\n\nRejected: the agent exited with 3\n\n  log in first")
    monkeypatch.setenv("NO_SUCH_KEY", "")
    repo.git(project, "config", "airlock.secret", "NO_SUCH_KEY")
    assert seen() == (2, "airlock failed: NO_SUCH_KEY is not set: export it first")


def test_a_person_sees_everything_the_reviewer_found(airlock):
    findings = [finding("blocking", "a.py", "one" * 1000), finding("note", "a.py", "two\nlines"), finding("blocking", "a.py", "three")]
    _, output = airlock("run", "../task.md", "--review", "--agent", reviewing(findings), terminal=True)
    assert output.endswith(f"\n\nNote: a.py: two lines\n\nRejected: a.py: {'one' * 1000}; a.py: three\n")
    _, output = airlock("run", "../task.md", "--review", "--agent", reviewing(findings[1:2]), terminal=True)
    assert "\n\nNote: a.py: two lines\n\nAccepted." in output


def test_what_the_agent_wrote_cannot_steer_the_terminal(airlock):
    _, output = airlock("run", "../task.md", "--agent", "printf 'bad\\033[2J\\rAccepted'; exit 1", terminal=True)
    assert output.endswith("\n\n  bad?[2J\n  Accepted\n")
    _, output = airlock("run", "../task.md", "--agent", "printf '\\0' > \"$(printf 'a\nAccepted')\"", terminal=True)
    assert output.endswith("\nRejected: a Accepted is binary\n")


def test_verify_finds_the_record_behind_a_commit(airlock):
    _, record = airlock("run", "../task.md")
    _, checked = airlock("verify")
    assert checked["records"] == 1
    assert airlock("verify", "--commit", record["commit"]) == (0, checked | {"accepted": record["id"]})
    # A commit whose tree never went through the gate has no record, however it got there.
    assert airlock("verify", "--commit", "HEAD") == (1, checked | {"accepted": None})
    # An empty name, as from an unset variable in a script, must not turn the check off.
    assert airlock("verify", "--commit", "") == (2, {"error": "no such commit: "})


def test_verify_notices_when_the_newest_lines_are_gone(airlock, project):
    airlock("run", "../task.md")
    _, earlier = airlock("verify")
    airlock("run", "../task.md")
    _, checked = airlock("verify")
    for kept in (earlier["latest"], checked["latest"]):
        assert airlock("verify", "--latest", kept) == (0, checked)
    path = project / ".git" / "airlock" / "ledger.jsonl"
    path.write_text(path.read_text().splitlines(keepends=True)[0])
    for expected in (checked["latest"], ""):   # empty, as from an unset variable in a script
        assert airlock("verify", "--latest", expected) == (2, {"error": "no line has that hash"})


def test_stats_summarise_where_runs_stopped(airlock):
    for agent in (FIX, FIX, WRONG, "echo true > test.sh", "exit 3"):
        airlock("run", "../task.md", "--agent", agent)
    assert airlock("stats") == (0, {
        "runs": 5, "accepted": 2, "stopped_at": {"agent": 1, "rules": 1, "tests": 1},
        "median_seconds": {"agent": 0.1, "tests": 0.1}})
