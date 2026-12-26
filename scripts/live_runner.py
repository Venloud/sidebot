"""Run SideBot inside one GitHub Actions job.

- restores saved state, then saves it every few minutes so a killed job loses little
- restarts the bot when it crashes, instead of ending the job
- loads new commits from main, and rolls back a commit that crashes on startup
"""
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BOT_DIR = ROOT / "SideBot"
STATE_DIR = ROOT / ".state"
STATE_FILES = (
    "announced_live.json", "member_profiles.json", "tiktok_users.txt", "twitch_users.txt",
    "social_links.json", "xp_scores.json", "dayone_access.json", "free_games_seen.json",
    "resource_links.json", "custom_commands.json", "welcome_join_receipts.json",
    "onboarding_state.json", "message_counts.json", "badges.json",
    "equipped_rank_badges.json", "vault_access.json", "polls.json",
)
CHECK_SECONDS = 60
SAVE_SECONDS = 300
MAX_SECONDS = 5 * 3600 + 40 * 60
GRACE_SECONDS = 25
STARTUP_SECONDS = 90   # a crash this soon after an update means the update is bad
HEALTHY_SECONDS = 600  # running this long resets the crash counter
MAX_CRASHES = 6
stop_requested = False


def request_stop(_signum, _frame):
    global stop_requested
    stop_requested = True


def log(message):
    print(f"[supervisor] {message}", flush=True)


def copy_state(source, destination):
    """Copy state files, replacing each one atomically."""
    destination.mkdir(exist_ok=True)
    for name in STATE_FILES:
        if (source / name).is_file():
            temporary = destination / f"{name}.copy.tmp"
            shutil.copyfile(source / name, temporary)
            os.replace(temporary, destination / name)


def git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True, text=True).stdout.strip()


def stop_bot(process):
    if process.poll() is not None:
        return
    process.send_signal(signal.SIGINT)
    for timeout, escalate in ((GRACE_SECONDS, process.terminate), (5, process.kill)):
        try:
            process.wait(timeout=timeout)
            return
        except subprocess.TimeoutExpired:
            escalate()
    process.wait()


class Supervisor:
    def __init__(self):
        self.crashes = 0
        self.previous_commit = None  # set while a new commit is on probation
        self.bad_commit = None
        self.launch()

    def launch(self):
        log("Launching SideBot")
        self.started = time.monotonic()
        self.process = subprocess.Popen([sys.executable, "-u", "bot.py"], cwd=BOT_DIR)

    def handle_exit(self):
        """Restart after a crash. Returns False once it is hopeless."""
        ran = time.monotonic() - self.started
        log(f"Bot stopped with exit code {self.process.returncode} after {ran:.0f}s")
        copy_state(BOT_DIR, STATE_DIR)
        if self.previous_commit and ran < STARTUP_SECONDS:
            self.bad_commit = git("rev-parse", "HEAD")
            log(f"Update {self.bad_commit[:12]} crashed on startup, rolling back")
            git("reset", "--hard", self.previous_commit)
            self.previous_commit = None
            self.launch()
            return True
        self.crashes = 1 if ran > HEALTHY_SECONDS else self.crashes + 1
        if self.crashes >= MAX_CRASHES:
            log("Too many crashes in a row, giving up")
            return False
        delay = min(60, 5 * 2 ** (self.crashes - 1))
        log(f"Restarting in {delay}s")
        wait_until = time.monotonic() + delay
        while time.monotonic() < wait_until and not stop_requested:
            time.sleep(1)
        if not stop_requested:
            self.launch()
        return True

    def check_for_updates(self):
        """Load a new commit from main, keeping the old code if it doesn't compile."""
        try:
            git("fetch", "--quiet", "--no-tags", "origin", "main")
            current, latest = git("rev-parse", "HEAD"), git("rev-parse", "origin/main")
            if latest in (current, self.bad_commit):
                return
            changed = git("diff", "--name-only", current, latest).splitlines()
            log(f"New commit {latest[:12]}; changed: {', '.join(changed)}")
            for path in git("ls-tree", "-r", "--name-only", latest, "SideBot").splitlines():
                if path.endswith(".py"):
                    compile(git("show", f"{latest}:{path}"), path, "exec")
            if "requirements.txt" in changed:
                subprocess.run(
                    [sys.executable, "-m", "pip", "install", "-q", "-r", "/dev/stdin"],
                    input=git("show", f"{latest}:requirements.txt"), text=True, check=True, cwd=ROOT,
                )
        except (subprocess.CalledProcessError, SyntaxError) as exc:
            log(f"Update rejected, keeping current code: {type(exc).__name__}")
            return
        if any(path.startswith("SideBot/") or path == "requirements.txt" for path in changed):
            log("Restarting to load new code")
            stop_bot(self.process)
            copy_state(BOT_DIR, STATE_DIR)
            git("reset", "--hard", latest)
            self.previous_commit = current
            self.launch()
        else:
            git("reset", "--hard", latest)


def main():
    if not os.getenv("DISCORD_TOKEN"):
        print("Missing DISCORD_TOKEN GitHub secret", file=sys.stderr)
        return 1
    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    STATE_DIR.mkdir(exist_ok=True)
    copy_state(STATE_DIR, BOT_DIR)
    now = time.monotonic()
    deadline, next_check, next_save = now + MAX_SECONDS, now + CHECK_SECONDS, now + SAVE_SECONDS
    supervisor = Supervisor()
    try:
        while not stop_requested and time.monotonic() < deadline:
            time.sleep(1)
            now = time.monotonic()
            if supervisor.process.poll() is not None:
                if not supervisor.handle_exit():
                    return 1
                continue
            if supervisor.previous_commit and now - supervisor.started >= STARTUP_SECONDS:
                supervisor.previous_commit = None  # the update survived probation
            if now >= next_save:
                next_save = now + SAVE_SECONDS
                copy_state(BOT_DIR, STATE_DIR)
            if now >= next_check:
                next_check = now + CHECK_SECONDS
                supervisor.check_for_updates()
        log("Run ending, stopping bot and saving state")
        return 0
    finally:
        stop_bot(supervisor.process)
        copy_state(BOT_DIR, STATE_DIR)


if __name__ == "__main__":
    sys.exit(main())
