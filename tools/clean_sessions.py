#!/usr/bin/env python3
"""Copy this project's Claude Code and Codex sessions into ai/sessions, private details removed.

    python3 tools/clean_sessions.py [--before 2027-01-01T13:11:52.180Z]

The original logs are only read, never changed. What happens to the copy:

1. Only sessions that ran in this folder are taken, and only what came before --before.
2. Only the conversation is kept: prompts, replies, tool calls and tool results.
   The tools' own bookkeeping (account details, connected tools, skills) is dropped.
3. Every term in the terms file is replaced. Emails, home folders, connector names, private
   workspace links and anything shaped like a secret are replaced too.
4. Images are dropped, because a script cannot see what is in them.
5. The result is searched again. If anything is left, the script exits with an error.

The terms file lives OUTSIDE the repo, because it lists the very things being hidden.
One per line, optionally with a replacement:   Acme Corp => [company]
"""

import argparse
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

TERMS_FILE = Path.home() / ".config" / "clean-sessions" / "terms.txt"
CONVERSATION = {"user", "assistant"}
CODEX_CALLS = {"function_call", "custom_tool_call"}
CODEX_RESULTS = {"function_call_output", "custom_tool_call_output"}
KEEP_FIELDS = ("type", "timestamp", "uuid", "parentUuid", "isSidechain", "isMeta")
SAFE_EMAIL = re.compile(r"@(?:example\.(?:com|org|net)|anthropic\.com|resend\.dev)$", re.I)
EMAIL = re.compile(r"[\w.+-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}")

PATTERNS = [
    (re.compile(r"(?s)<system-reminder>.*?</system-reminder>"), "[system reminder removed]"),
    (re.compile(r"(?s)<INSTRUCTIONS>.*?</INSTRUCTIONS>"), "[instructions removed]"),
    (re.compile(r"data:image/[\w.+-]+;base64,[A-Za-z0-9+/=]+"), "[image removed]"),
    (re.compile(r"/w/[A-Za-z0-9_-]{16,}"), "/w/[private link]"),
    (re.compile(r"/Users/(?!me\b)[^/\s\"'\\]+"), "/Users/me"),
    (re.compile(r"-Users-(?!me-)[A-Za-z0-9.]+-"), "-Users-me-"),
    (re.compile(r"claude_ai_[A-Za-z0-9-]+(?:_[A-Za-z0-9-]+)*"), "connector"),
    (re.compile(r"\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{10,}"), "[secret]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"), "[secret]"),
    (re.compile(r"\bwhsec_[A-Za-z0-9+/=]{16,}"), "[secret]"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"), "[secret]"),
    (re.compile(r"\bxox[a-z]-[A-Za-z0-9-]{10,}"), "[secret]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[secret]"),
    (re.compile(r"\beyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{10,}"), "[secret]"),
    (re.compile(r"(?<=://)[^\s/:@\"']+:[^\s/@\"']+(?=@)"), "[credentials]"),
]


def load_terms(path):
    """Return (pattern, replacement) pairs, longest first so parts never hide wholes."""
    terms = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            term, _, replacement = (part.strip() for part in line.partition("=>"))
            terms.append((term, replacement or "[removed]"))
    terms.sort(key=lambda pair: -len(pair[0]))
    return [(re.compile(re.escape(term), re.I), replacement) for term, replacement in terms]


def clean_text(text, terms):
    for pattern, replacement in terms + PATTERNS:
        text = pattern.sub(lambda _match, value=replacement: value, text)
    return EMAIL.sub(lambda m: m[0] if SAFE_EMAIL.search(m[0]) else "[email]", text)


def clean(value, terms):
    if isinstance(value, str):
        return clean_text(value, terms)
    if isinstance(value, list):
        return [clean(item, terms) for item in value]
    if isinstance(value, dict):
        if value.get("type") == "image":
            return {"type": "text", "text": "[image removed]"}
        # "signature" is an opaque blob attached to thinking blocks.
        return {clean_text(k, terms): clean(v, terms) for k, v in value.items() if k != "signature"}
    return value


def from_claude(entry):
    """The part of a Claude Code record worth keeping, or None."""
    if entry.get("type") not in CONVERSATION:
        return None
    slim = {key: entry[key] for key in KEEP_FIELDS if key in entry}
    message = entry.get("message") or {}
    slim["message"] = {k: message[k] for k in ("role", "model", "content") if k in message}
    return slim


def from_codex(entry):
    """The same for Codex. It logs most things twice, so only its `response_item`s are used."""
    part, kind = entry.get("payload") or {}, entry.get("type")
    if kind == "turn_context":
        keep = ("model", "effort")
    elif kind != "response_item":
        return None
    elif part.get("type") == "message" and part.get("role") in CONVERSATION:
        keep = ("type", "role", "content")
    elif part.get("type") in CODEX_CALLS:
        keep = ("type", "name", "arguments", "input", "call_id")
    elif part.get("type") in CODEX_RESULTS:
        keep = ("type", "output", "call_id")
    elif part.get("type") == "reasoning" and part.get("summary"):
        keep = ("type", "summary")  # the rest is encrypted
    else:
        return None
    payload = {key: part[key] for key in keep if key in part}
    return {"timestamp": entry.get("timestamp"), "type": kind, "payload": payload}


def clean_file(source, target, terms, pick, before=None):
    kept = dropped = 0
    lines = []
    with source.open(encoding="utf-8") as raw_lines:
        for raw in raw_lines:
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError:  # a half-written last line while a session is open
                dropped += 1
                continue
            slim = pick(entry)
            if slim is None or (before and not _is_before(slim.get("timestamp"), before)):
                dropped += 1
                continue
            lines.append(json.dumps(clean(slim, terms), ensure_ascii=False))
            kept += 1
    if kept:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return kept, dropped


def _is_before(timestamp, before):
    return bool(timestamp) and datetime.fromisoformat(timestamp) < before


def codex_sessions(folder, project):
    """Codex keeps every project's sessions together, so take only those that ran in this one."""
    for path in sorted(folder.rglob("*.jsonl")):
        with path.open(encoding="utf-8") as lines:
            try:
                first = json.loads(lines.readline())
            except json.JSONDecodeError:
                continue
        ran_in = Path((first.get("payload") or {}).get("cwd") or "/")
        if ran_in == project or project in ran_in.parents:
            yield path


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _strings(item)


def leftovers(path, terms):
    """What is still there, looking at the words themselves rather than at their JSON escapes."""
    with path.open(encoding="utf-8") as lines:
        text = "\n".join(word for line in lines for word in _strings(json.loads(line)))
    found = [p.pattern for p, _ in terms + PATTERNS if p.search(text)]
    found += [m for m in set(EMAIL.findall(text)) if not SAFE_EMAIL.search(m)]
    return found


def _moment(text):
    moment = datetime.fromisoformat(text)
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def main():
    project = Path(__file__).resolve().parent.parent
    folder = re.sub(r"[^A-Za-z0-9]", "-", str(project))
    parser = argparse.ArgumentParser(description="Copy sessions with private details removed.")
    parser.add_argument("--claude", type=Path, default=Path.home() / ".claude/projects" / folder)
    parser.add_argument("--codex", type=Path, default=Path.home() / ".codex/sessions")
    parser.add_argument("--out", type=Path, default=project / "ai" / "sessions")
    parser.add_argument("--terms", type=Path, default=TERMS_FILE)
    parser.add_argument("--before", type=_moment, help="leave out everything from this time on")
    args = parser.parse_args()

    if not args.terms.exists():
        sys.exit(f"No terms file at {args.terms}. Create it first, one private term per line.")
    terms = load_terms(args.terms)
    jobs = [
        (path, args.out / "claude-code" / path.relative_to(args.claude), from_claude)
        for path in sorted(args.claude.rglob("*.jsonl"))
    ]
    jobs += [
        (path, args.out / "codex" / path.name, from_codex)
        for path in codex_sessions(args.codex, project)
    ]
    if not jobs:
        sys.exit(f"No sessions of {project} found")

    failed = False
    for source, target, pick in jobs:
        kept, dropped = clean_file(source, target, terms, pick, args.before)
        if not kept:
            print(f"{source.name}: nothing to keep")
            continue
        problems = leftovers(target, terms)
        failed = failed or bool(problems)
        verdict = f"STILL FOUND {problems}" if problems else "clean"
        print(f"{target}: kept {kept}, dropped {dropped}, {verdict}")
    if failed:
        sys.exit("Private details remain. Do not commit these files.")
    print("Now read the result yourself before committing. A script cannot spot everything.")


if __name__ == "__main__":
    main()
