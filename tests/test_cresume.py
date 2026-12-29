"""scripts/cresume: spotting dead Claude windows and naming their sessions.

Resuming types a command into someone's Terminal, so most of these check that
it leaves a window alone. Stdlib and pytest only; Terminal is never touched.
"""

import importlib.machinery
import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "cresume"
loader = importlib.machinery.SourceFileLoader("cresume", str(SCRIPT))
spec = importlib.util.spec_from_loader("cresume", loader)
cresume = importlib.util.module_from_spec(spec)
loader.exec_module(cresume)

RULE = "─" * 80
SAID = ("The badger crossed the allotment twice before breakfast, ignoring the "
        "carefully arranged marigolds and heading straight for the compost heap.")
OTHER = ("Soldering the third regulator fixed the voltage rail, although the "
         "display still flickers whenever the relay on the second board closes.")


def window(text=SAID, draft="", footer="  -- INSERT -- ⏵⏵ auto mode on (shift+tab to cycle)",
           after="martin@mu nakomis % "):
    return "\n".join([f"⏺ {text}", "", RULE, f"❯\xa0{draft}", RULE, footer,
                      "  [Restored 29 Dec 2026 at 12:44:34]",
                      "Last login: Tue Dec 29 12:44:32 on ttys022", after])


def tab(history, tty="/dev/ttys001", busy=False, processes=("login", "-zsh")):
    return {"tty": tty, "busy": busy, "processes": list(processes), "history": history}


@pytest.fixture
def claude(tmp_path, monkeypatch):
    """A fake ~/.claude; returns a function that adds a session to it."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(cresume, "CLAUDE_DIR", home / ".claude")

    def add(sid, text, folder="repo", title=None, recorded_cwd=None, make=True):
        cwd = home / folder
        if make:
            cwd.mkdir(parents=True, exist_ok=True)
        project = cresume.re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
        path = home / ".claude" / "projects" / project / f"{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [{"parentUuid": None, "type": "assistant", "cwd": recorded_cwd or str(cwd),
                 "message": {"content": [{"type": "text", "text": text}]}}]
        if title:
            rows.append({"type": "custom-title", "customTitle": title})
        path.write_text("\n".join(json.dumps(r) for r in rows) + '\n{"cut off')
        return cwd

    return add


def test_dead_window_is_recognised():
    w = cresume.parse_window(window(draft="half a thought"))
    assert w["mode"] == "auto"
    assert w["draft"] == "half a thought"
    assert "badger" in w["text"]


@pytest.mark.parametrize("after", [
    "martin@mu nakomis %", "%" + " " * 90 + "martin@mu nakomis %", "%\nmartin@mu nakomis %", ""])
def test_fresh_prompt_variants(after):
    assert cresume.parse_window(window(after=after))


@pytest.mark.parametrize("history", [
    window(after="martin@mu nakomis % ls"),
    window(after="martin@mu nakomis % ls\nREADME.md\nmartin@mu nakomis %"),
    window().split("  [Restored")[0],
    "martin@mu 3d % ls\nbase.stl\n  [Restored 29 Dec 2026 at 12:44:30]\nmartin@mu 3d %",
    window(footer="Resume this session with:\nclaude --resume x\nmartin@mu nakomis % "),
], ids=["typed", "used", "never-restored", "plain-shell", "claude-had-exited"])
def test_other_windows_are_left_alone(history):
    assert cresume.parse_window(history) is None


def test_window_resumed_since_the_restart_is_left_alone():
    assert cresume.dead_window(tab(window(), busy=True)) is None
    assert cresume.dead_window(tab(window(), processes=["login", "-zsh", "claude"])) is None


def test_window_is_matched_by_its_text(claude):
    claude("aaa", OTHER, title="regulator")
    cwd = claude("bbb", SAID, title="badger")
    ready, skipped = cresume.plan([tab(window())])
    assert not skipped
    assert ready[0]["session"] == {"id": "bbb", "cwd": str(cwd), "title": "badger"}


def test_wrapping_and_markdown_do_not_matter(claude):
    claude("bbb", SAID.replace("badger", "**badger**"))
    ready, _ = cresume.plan([tab(window(SAID.replace(" before", "\n  before")))])
    assert ready[0]["session"]["id"] == "bbb"


def test_no_guessing(claude):
    claude("aaa", OTHER)
    ready, skipped = cresume.plan([tab(window())])
    assert not ready and "no transcript" in skipped[0][1]
    claude("bbb", SAID)
    claude("ccc", SAID, folder="copy")
    ready, skipped = cresume.plan([tab(window())])
    assert not ready and "no transcript" in skipped[0][1]


def test_same_session_is_never_opened_twice(claude, monkeypatch):
    claude("bbb", SAID)
    ready, skipped = cresume.plan([tab(window()), tab(window(), tty="/dev/ttys002")])
    assert len(ready) == 1 and "already open" in skipped[0][1]
    monkeypatch.setattr(cresume, "live_sessions", lambda: {"bbb"})
    ready, skipped = cresume.plan([tab(window())])
    assert not ready and "already open" in skipped[0][1]


def test_session_copied_from_another_mac(monkeypatch):
    monkeypatch.setenv("HOME", "/Users/here")
    assert cresume.session_dir(["/Users/there/repo"], "-Users-here-repo") == "/Users/here/repo"
    assert cresume.session_dir(["/Users/there/repo/.claude/worktrees/x"],
                               "-Users-here-repo--claude-worktrees-x") == "/Users/here/repo"
    assert cresume.session_dir(["/tmp/elsewhere"], "-Users-here-repo") is None


def test_missing_folder_is_skipped(claude):
    claude("bbb", SAID, make=False)
    ready, skipped = cresume.plan([tab(window())])
    assert not ready and "no longer exists" in skipped[0][1]


def test_command_quotes_the_folder():
    s = {"id": "bbb", "cwd": "/tmp/my repo"}
    assert cresume.resume_command(s, "auto") == \
        "cd '/tmp/my repo' && claude --resume bbb --permission-mode auto"
    assert cresume.resume_command(s, None).endswith("--resume bbb")


@pytest.mark.parametrize("answer,want", [
    ("y", [0, 1, 2, 3]), ("1,3-4", [0, 2, 3]), ("2 9", [1]), ("", []), ("n", []), ("1,x", [])])
def test_choose(answer, want):
    assert cresume.choose(answer, 4) == want
