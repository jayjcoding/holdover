"""The session logs are published, so the script that cleans them must not miss anything."""

import json
import subprocess
import sys
from pathlib import Path

PROJECT = Path(__file__).parent.parent
SCRIPT = PROJECT / "tools" / "clean_sessions.py"
LINK = "/w/" + "Ab3_" * 8
WHEN = "2026-12-31T10:00:00.000Z"


def write(path, *entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(entry) + "\n" for entry in entries))


def codex(kind, when=WHEN, **payload):
    return {"timestamp": when, "type": kind, "payload": payload}


def said(text, when=WHEN, role="user"):
    content = [{"type": "input_text", "text": text}]
    return codex("response_item", when, type="message", role=role, content=content)


def run(tmp_path, *more):
    (tmp_path / "terms.txt").write_text("Acme Corp => [company]\n")
    folders = [f"--{name}={tmp_path / name}" for name in ("claude", "codex", "out")]
    terms = f"--terms={tmp_path / 'terms.txt'}"
    done = subprocess.run(
        [sys.executable, SCRIPT, *folders, terms, *more], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return {path.name: path.read_text() for path in (tmp_path / "out").rglob("*.jsonl")}


def test_codex_sessions_are_cleaned(tmp_path):
    write(
        tmp_path / "codex/2026/ours.jsonl",
        codex("session_meta", cwd=str(PROJECT), creator_user_id="user-123"),
        codex("turn_context", model="some-model", effort="high", sandbox_policy="x"),
        said("Look at Acme Corp, mail me@work.test, open https://x.test" + LINK),
        said("secret rules", role="developer"),
        codex("response_item", type="reasoning", summary=[], encrypted_content="blob"),
        codex("response_item", type="custom_tool_call", name="exec", input="ls", call_id="1"),
        codex("response_item", type="custom_tool_call_output", call_id="1",
              output=[{"type": "input_image", "image_url": "data:image/png;base64,iVBORw0K"}]),
        codex("event_msg", type="item_completed", item="a second copy"),
    )  # fmt: skip
    text = run(tmp_path)["ours.jsonl"]
    for gone in ("Acme", "me@work.test", LINK, "user-123", "secret rules", "blob", "iVBOR"):
        assert gone not in text
    for kept in ("[company]", "[email]", "/w/[private link]", "some-model", '"ls"'):
        assert kept in text
    assert len(text.splitlines()) == 4


def test_other_projects_are_left_alone(tmp_path):
    elsewhere = PROJECT.parent / (PROJECT.name + "-other")
    write(tmp_path / "codex/theirs.jsonl", codex("session_meta", cwd=str(elsewhere)), said("no"))
    write(tmp_path / "codex/ours.jsonl", codex("session_meta", cwd=str(PROJECT)), said("yes"))
    assert set(run(tmp_path)) == {"ours.jsonl"}


def test_nothing_from_the_cut_off_onwards_is_kept(tmp_path):
    early, cut, late = (f"2026-12-31T10:00:0{n}.000Z" for n in (1, 2, 3))
    write(
        tmp_path / "claude/one.jsonl",
        *(
            {"type": "user", "timestamp": when, "message": {"role": "user", "content": words}}
            for when, words in ((early, "first"), (cut, "the last message"), (late, "after"))
        ),
    )
    write(tmp_path / "claude/two.jsonl", {"type": "user", "timestamp": late, "message": {}})
    texts = run(tmp_path, f"--before={cut}")
    assert set(texts) == {"one.jsonl"} and len(texts["one.jsonl"].splitlines()) == 1


def test_images_in_claude_sessions_are_dropped(tmp_path):
    image = {"type": "image", "source": {"type": "base64", "data": "iVBORw0K"}}
    result = {"type": "tool_result", "content": [image]}
    message = {"role": "user", "content": [result]}
    write(tmp_path / "claude/a.jsonl", {"type": "user", "timestamp": WHEN, "message": message})
    text = run(tmp_path)["a.jsonl"]
    assert "iVBOR" not in text and "[image removed]" in text
