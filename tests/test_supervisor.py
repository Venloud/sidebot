"""Run the real supervisor against a throwaway git repo and a fake bot."""
import json
import subprocess

import pytest

import live_runner


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout.strip()


GOOD = "import time\nprint('v1', flush=True)\ntime.sleep(600)\n"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    origin, work = tmp_path / "origin", tmp_path / "work"
    (origin / "SideBot").mkdir(parents=True)
    git(origin, "init", "-q", "-b", "main")
    (origin / "SideBot" / "bot.py").write_text(GOOD)
    (origin / ".gitignore").write_text(".state/\nSideBot/*.json\n")
    git(origin, "add", "-A"); git(origin, "commit", "-qm", "v1")
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    monkeypatch.setattr(live_runner, "ROOT", work)
    monkeypatch.setattr(live_runner, "BOT_DIR", work / "SideBot")
    monkeypatch.setattr(live_runner, "STATE_DIR", work / ".state")
    return origin, work


def push(origin, source):
    (origin / "SideBot" / "bot.py").write_text(source)
    git(origin, "add", "-A"); git(origin, "commit", "-qm", "next")


def test_update_keeps_member_data_and_bad_updates_roll_back(repo):
    origin, work = repo
    supervisor = live_runner.Supervisor()
    try:
        data = work / "SideBot" / "custom_commands.json"
        data.write_text(json.dumps({"commands": {"1": {"rules": "be nice"}}}))
        first = git(work, "rev-parse", "HEAD")

        push(origin, "def broken(:\n")
        supervisor.check_for_updates()
        assert git(work, "rev-parse", "HEAD") == first and supervisor.process.poll() is None

        push(origin, "raise SystemExit(1)\n")
        supervisor.check_for_updates()
        supervisor.process.wait(timeout=10)
        assert supervisor.handle_exit()
        assert git(work, "rev-parse", "HEAD") == first and supervisor.process.poll() is None
        assert "be nice" in data.read_text() and (work / ".state" / "custom_commands.json").is_file()

        supervisor.check_for_updates()  # must not retry the commit that crashed
        assert git(work, "rev-parse", "HEAD") == first
    finally:
        supervisor.process.kill()


def test_crash_restarts_then_gives_up(repo, monkeypatch):
    monkeypatch.setattr(live_runner.time, "sleep", lambda _: None)
    monkeypatch.setattr(live_runner, "min", lambda *_: 0, raising=False)
    (repo[1] / "SideBot" / "bot.py").write_text("raise SystemExit(1)\n")
    supervisor = live_runner.Supervisor()
    outcomes = []
    for _ in range(live_runner.MAX_CRASHES):
        supervisor.process.wait(timeout=10)
        outcomes.append(supervisor.handle_exit())
    assert outcomes == [True] * (live_runner.MAX_CRASHES - 1) + [False]
