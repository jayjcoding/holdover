#!/usr/bin/env python3
"""Copy this project's Claude Code sessions into ai/sessions with private details removed.

    python3 tools/clean_sessions.py [--out DIR]

The original logs are only read, never changed. What happens to the copy:

1. Only the conversation is kept: prompts, replies, tool calls and tool results.
   Claude Code's own bookkeeping (account details, connected tools, skills) is dropped.
2. Every term in the terms file is replaced. Emails, home folders, connector names
   and anything shaped like a secret are replaced too.
3. The result is searched again. If anything is left, the script exits with an error.

The terms file lives OUTSIDE the repo, because it lists the very things being hidden.
One per line, optionally with a replacement:   Acme Corp => [company]
"""

import argparse
import json
import re
import sys
from pathlib import Path

TERMS_FILE = Path.home() / ".config" / "clean-sessions" / "terms.txt"
CONVERSATION = {"user", "assistant"}
KEEP_FIELDS = ("type", "timestamp", "uuid", "parentUuid", "isSidechain", "isMeta")
SAFE_EMAIL = re.compile(r"@(?:example\.(?:com|org|net)|anthropic\.com|resend\.dev)$", re.I)
EMAIL = re.compile(r"[\w.+-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}")

PATTERNS = [
    (re.compile(r"(?s)<system-reminder>.*?</system-reminder>"), "[system reminder removed]"),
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
        # "signature" is an opaque blob attached to thinking blocks.
        return {clean_text(k, terms): clean(v, terms) for k, v in value.items() if k != "signature"}
    return value


def clean_file(source, target, terms):
    kept = dropped = 0
    lines = []
    for raw in source.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:  # a half-written last line while a session is open
            dropped += 1
            continue
        if entry.get("type") not in CONVERSATION:
            dropped += 1
            continue
        slim = {key: entry[key] for key in KEEP_FIELDS if key in entry}
        message = entry.get("message") or {}
        slim["message"] = {k: message[k] for k in ("role", "model", "content") if k in message}
        lines.append(json.dumps(clean(slim, terms), ensure_ascii=False))
        kept += 1
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return kept, dropped


def leftovers(path, terms):
    text = path.read_text(encoding="utf-8")
    found = [p.pattern for p, _ in terms + PATTERNS if p.search(text)]
    found += [m for m in set(EMAIL.findall(text)) if not SAFE_EMAIL.search(m)]
    return found


def main():
    project = Path(__file__).resolve().parent.parent
    folder_name = re.sub(r"[^A-Za-z0-9]", "-", str(project))
    parser = argparse.ArgumentParser(description="Copy sessions with private details removed.")
    parser.add_argument("--logs", type=Path, default=Path.home() / ".claude/projects" / folder_name)
    parser.add_argument("--out", type=Path, default=project / "ai" / "sessions")
    parser.add_argument("--terms", type=Path, default=TERMS_FILE)
    args = parser.parse_args()

    if not args.terms.exists():
        sys.exit(f"No terms file at {args.terms}. Create it first, one private term per line.")
    terms = load_terms(args.terms)
    sources = sorted(args.logs.rglob("*.jsonl"))
    if not sources:
        sys.exit(f"No sessions found in {args.logs}")

    failed = False
    for source in sources:
        target = args.out / source.relative_to(args.logs)
        kept, dropped = clean_file(source, target, terms)
        problems = leftovers(target, terms)
        failed = failed or bool(problems)
        verdict = f"STILL FOUND {problems}" if problems else "clean"
        print(f"{target}: kept {kept}, dropped {dropped}, {verdict}")
    if failed:
        sys.exit("Private details remain. Do not commit these files.")
    print("Now read the result yourself before committing. A script cannot spot everything.")


if __name__ == "__main__":
    main()
