#!/usr/bin/env python3
"""Collect Claude Code usage statistics for a recap.

Reads the local Claude Code data directory (default: ~/.claude) and writes one
JSON file with every number the recap needs. Standard library only, no network.

    python3 collect.py --out ~/claude-recap/stats.json

Nothing is uploaded anywhere. The output file contains project names, session
titles and (unless --no-prompt-text is given) short excerpts of your prompts,
so keep it out of public repositories.
"""
from __future__ import annotations

import argparse
import bisect
import json
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from multiprocessing import Pool

SCHEMA_VERSION = 1
DEFAULT_RETENTION_DAYS = 30
IDLE_GAP_S = 5 * 60          # a pause longer than this ends an "active" stretch
PARALLEL_GAP_S = 2 * 60      # same idea, for the "agents working at once" count
UNATTENDED_AFTER_S = 15 * 60  # Claude still working this long after your last prompt
WORDS_PER_TOKEN = 0.75
WORDS_PER_NOVEL = 90_000
WORDS_IN_ENGLISH_WIKIPEDIA = 5_000_000_000   # rough, for a sense of scale only
HUMAN_SOURCES = ("typed", "queued", "suggestion_accepted")
SKIP_PREFIX = '{"type":"api-request'   # request mirrors: large and not needed
NOT_A_PROMPT = ("<", "[", "This session is being continued", "Another Claude session",
                "Caveat:", "Base directory for this skill")
SHELL_WORDS = {"for", "while", "if", "do", "then", "else", "case", "until", "function", "export",
               "set", "source", "echo", "printf", "true", "false", "test", "eval", "read", "local"}

# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------


def parse_ts(value):
    """ISO-8601 string (or epoch milliseconds) to epoch seconds, else None."""
    if isinstance(value, (int, float)):
        return value / 1000.0 if value > 1e11 else float(value)
    if not isinstance(value, str) or len(value) < 19:
        return None
    try:
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def text_of(content):
    """Plain text of a message `content` field (string or block list)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            b.get("text", "") for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


RE_ABS_RIGHT = re.compile(
    r"you(?:'|’| a)?re absolutely right|du hast (?:völlig|vollkommen|absolut|natürlich) recht"
    r"|tienes toda la razón|vous avez (?:tout à fait|absolument) raison",
    re.I,
)
RE_RIGHT = re.compile(
    r"you(?:'|’| a)?re (?:absolutely |completely |totally )?right|du hast (?:\w+ )?recht"
    r"|good catch|tienes (?:toda la )?razón|vous avez (?:\w+ ){0,3}raison",
    re.I,
)
RE_SORRY = re.compile(
    r"\b(?:sorry|apologi[sz]e|my mistake|my bad|entschuldig\w*|mein fehler|tut mir leid"
    r"|lo siento|désolé)\b",
    re.I,
)
RE_BASH_HEAD = re.compile(r"^(?:\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S*|sudo|time|command|exec|cd\s+\S+\s*(?:&&|;))\s*)*([A-Za-z0-9_./-]+)")


def bash_head(command):
    """The program a shell command starts with ('git', 'npm', ...)."""
    if not isinstance(command, str):
        return None
    m = RE_BASH_HEAD.match(command.strip())
    if not m:
        return None
    head = os.path.basename(m.group(1))
    if len(head) < 2 or head in SHELL_WORDS or "=" in head:
        return None
    return head[:24]


def line_count(value):
    if not isinstance(value, str) or not value:
        return 0
    return value.count("\n") + (0 if value.endswith("\n") else 1)


# --------------------------------------------------------------------------
# Pass 1: one transcript file -> compact records (runs in worker processes)
# --------------------------------------------------------------------------


def parse_file(job):
    path, is_sub = job
    msgs = {}        # assistant message id -> record
    prompts = {}     # user line uuid -> record (human prompts only)
    guessed = {}     # same, for lines that carry no explicit prompt source
    has_source = False
    marks = {}       # uuid -> (kind, ts), for things that must be counted once
    api_errors = []  # epoch seconds
    turns = []       # (ts, duration_ms, message_count)
    compactions = []  # (ts, trigger, pre_tokens)
    counts = Counter()
    slash = Counter()
    mcp_connected = set()
    stamps = []      # epoch seconds of assistant/user lines, for active time
    info = {"sid": None, "cwd": None, "entry": None, "title": None}

    try:
        handle = open(path, "r", encoding="utf-8", errors="replace")
    except OSError:
        return None
    with handle:
        for raw in handle:
            if raw.startswith(SKIP_PREFIX) or len(raw) < 3:
                continue
            try:
                d = json.loads(raw)
            except ValueError:
                counts["unparsed_lines"] += 1
                continue
            if not isinstance(d, dict):
                continue
            kind = d.get("type")
            if info["sid"] is None and d.get("sessionId"):
                info["sid"] = d["sessionId"]
            if info["cwd"] is None and d.get("cwd"):
                info["cwd"] = d["cwd"]
            if info["entry"] is None and d.get("entrypoint"):
                info["entry"] = d["entrypoint"]

            if kind == "assistant":
                m = d.get("message")
                if not isinstance(m, dict):
                    continue
                ts = parse_ts(d.get("timestamp"))
                if d.get("isApiErrorMessage"):
                    api_errors.append(ts)
                    continue
                model = m.get("model") or ""
                if model.startswith("<"):
                    continue
                if ts:
                    stamps.append(ts)
                mid = m.get("id") or d.get("uuid")
                rec = msgs.get(mid)
                if rec is None:
                    rec = msgs[mid] = {
                        "ts": ts, "model": model, "cwd": d.get("cwd"),
                        "side": bool(d.get("isSidechain")) or is_sub,
                        "effort": d.get("effort"),
                        "in": 0, "out": 0, "cr": 0, "cw": 0, "web": 0,
                        "tools": {}, "chars": 0, "abs": 0, "right": 0, "sorry": 0,
                    }
                u = m.get("usage") or {}
                # The same usage block is repeated on every line of a message.
                rec["in"] = max(rec["in"], u.get("input_tokens") or 0)
                rec["out"] = max(rec["out"], u.get("output_tokens") or 0)
                rec["cr"] = max(rec["cr"], u.get("cache_read_input_tokens") or 0)
                rec["cw"] = max(rec["cw"], u.get("cache_creation_input_tokens") or 0)
                stu = u.get("server_tool_use") or {}
                rec["web"] = max(rec["web"], (stu.get("web_search_requests") or 0)
                                 + (stu.get("web_fetch_requests") or 0))
                for b in m.get("content") or ():
                    if not isinstance(b, dict):
                        continue
                    bt = b.get("type")
                    if bt == "tool_use":
                        name = b.get("name") or "?"
                        inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                        detail = None
                        if name == "Skill":
                            detail = inp.get("skill")
                        elif name in ("Agent", "Task"):
                            detail = [inp.get("subagent_type") or "general-purpose", inp.get("model")]
                        elif name == "Bash":
                            detail = bash_head(inp.get("command"))
                        elif name in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
                            fp = inp.get("file_path") or inp.get("notebook_path") or ""
                            ext = os.path.splitext(fp)[1].lower()[:10]
                            if name == "Write":
                                added, removed = line_count(inp.get("content")), 0
                            elif name == "MultiEdit":
                                edits = inp.get("edits") or []
                                added = sum(line_count(e.get("new_string")) for e in edits if isinstance(e, dict))
                                removed = sum(line_count(e.get("old_string")) for e in edits if isinstance(e, dict))
                            else:
                                added = line_count(inp.get("new_string") or inp.get("new_source"))
                                removed = line_count(inp.get("old_string"))
                            detail = [ext, added, removed]
                        rec["tools"][b.get("id") or len(rec["tools"])] = [name, detail]
                    elif bt == "text" and not rec["side"]:
                        t = b.get("text") or ""
                        rec["chars"] += len(t)
                        if RE_ABS_RIGHT.search(t):
                            rec["abs"] = 1
                        if RE_RIGHT.search(t):
                            rec["right"] = 1
                        if RE_SORRY.search(t):
                            rec["sorry"] = 1

            elif kind == "user":
                m = d.get("message")
                if not isinstance(m, dict):
                    continue
                ts = parse_ts(d.get("timestamp"))
                if ts:
                    stamps.append(ts)
                content = m.get("content")
                uid = d.get("uuid")
                if isinstance(content, list):
                    for b in content:
                        if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("is_error"):
                            marks[(uid, b.get("tool_use_id"))] = ("tool_error", ts)
                if is_sub or d.get("isSidechain"):
                    continue
                text = text_of(content)
                head = text.lstrip()[:40]
                if head.startswith("[Request interrupted"):
                    marks[uid] = ("interrupt", ts)
                    continue
                if head.startswith("[Usage limit reached"):
                    marks[uid] = ("usage_limit", ts)
                    continue
                if head.startswith("<command-name>") or head.startswith("<command-message>"):
                    mm = re.search(r"<command-name>\s*/?([^<\s]+)", text)
                    if mm:
                        marks[uid] = ("slash:" + mm.group(1)[:40], ts)
                    continue
                if head.startswith("<bash-input>"):
                    marks[uid] = ("bang", ts)
                    continue
                source = d.get("promptSource")
                if source is not None:
                    has_source = True
                    human = source in HUMAN_SOURCES
                else:  # only transcripts from older versions carry no source
                    origin = (d.get("origin") or {}).get("kind") or d.get("turnOrigin")
                    human = (
                        origin in (None, "human") and not d.get("isMeta")
                        and not d.get("isCompactSummary") and bool(text.strip())
                        and not head.startswith(NOT_A_PROMPT)
                    )
                if not human or not text.strip():
                    continue
                images = sum(1 for b in content if isinstance(b, dict) and b.get("type") == "image") \
                    if isinstance(content, list) else 0
                target = prompts if source is not None else guessed
                target[uid] = {"ts": ts, "cwd": d.get("cwd"), "text": text, "img": images,
                               "source": source or "typed", "mode": d.get("permissionMode")}

            elif kind == "system":
                sub = d.get("subtype")
                ts = parse_ts(d.get("timestamp"))
                if sub == "turn_duration" and not is_sub:
                    turns.append((ts, d.get("durationMs") or 0, d.get("messageCount") or 0))
                elif sub == "compact_boundary":
                    meta = d.get("compactMetadata") or {}
                    compactions.append((ts, meta.get("trigger"), meta.get("preTokens") or 0))
                elif sub and sub.startswith("model_refusal"):
                    marks[d.get("uuid")] = ("refusal", ts)
                elif sub == "local_command":
                    cmd = (d.get("commandRun") or {}).get("command")
                    if cmd:
                        marks[d.get("uuid")] = ("slash:" + str(cmd)[:40], ts)

            elif kind == "attachment":
                a = d.get("attachment")
                if isinstance(a, dict):
                    at = a.get("type")
                    if at == "mcp_instructions_delta":
                        mcp_connected.update(n for n in a.get("addedNames") or () if isinstance(n, str))
                    elif at == "queued_command":
                        # A prompt typed while Claude was still working.
                        origin = a.get("origin")
                        origin = origin.get("kind") if isinstance(origin, dict) else None
                        text = text_of(a.get("prompt"))
                        if (origin == "human" and a.get("commandMode", "prompt") == "prompt"
                                and not is_sub and not d.get("isSidechain")
                                and text.strip() and not text.lstrip().startswith(NOT_A_PROMPT)):
                            ts = parse_ts(a.get("timestamp")) or parse_ts(d.get("timestamp"))
                            pr = a.get("prompt")
                            images = sum(1 for b in pr if isinstance(b, dict) and b.get("type") == "image") \
                                if isinstance(pr, list) else 0
                            prompts[a.get("source_uuid") or d.get("uuid")] = {
                                "ts": ts, "cwd": d.get("cwd"), "text": text, "img": images, "source": "mid_turn"}
                            if ts:
                                stamps.append(ts)
                    elif at == "deferred_tools_delta":
                        for n in a.get("addedNames") or ():
                            if isinstance(n, str) and n.startswith("mcp__"):
                                parts = n.split("__")
                                if len(parts) >= 3:
                                    mcp_connected.add(parts[1])

            elif kind == "ai-title":
                if d.get("aiTitle"):
                    info["title"] = d["aiTitle"]

    agent = None
    if is_sub:
        try:
            with open(path[:-6] + ".meta.json", "r", encoding="utf-8") as fh:
                meta = json.load(fh)
            agent = {"type": meta.get("agentType"), "builtin": bool(meta.get("isBuiltIn")),
                     "model": meta.get("model")}
        except (OSError, ValueError):
            agent = {"type": None, "builtin": None, "model": None}

    if not has_source:
        # A file from a version that never recorded the source: trust the guess.
        prompts.update(guessed)
    stamps.sort()
    return {
        "path": path, "sub": is_sub, "info": info, "agent": agent,
        "msgs": msgs, "prompts": prompts, "marks": marks, "turns": turns,
        "compactions": compactions, "counts": dict(counts), "api_errors": api_errors,
        "mcp": sorted(mcp_connected), "stamps": stamps,
    }


def find_transcripts(claude_dir, since_ts):
    """All transcript files touched since `since_ts`, as (path, is_subagent)."""
    root = os.path.join(claude_dir, "projects")
    jobs = []
    for dirpath, _dirs, files in os.walk(root):
        is_sub = os.sep + "subagents" in dirpath[len(root):]
        for name in files:
            if not name.endswith(".jsonl"):
                continue
            full = os.path.join(dirpath, name)
            try:
                st = os.stat(full)
            except OSError:
                continue
            if st.st_mtime < since_ts:
                continue
            jobs.append((st.st_size, full, is_sub))
    jobs.sort(reverse=True)  # big files first keeps the pool evenly loaded
    return [(p, s) for _size, p, s in jobs]


# --------------------------------------------------------------------------
# Projects and git
# --------------------------------------------------------------------------

def mcp_key(name):
    """'claude.ai Gmail' and 'claude_ai_Gmail' are the same server."""
    return re.sub(r"[^a-z0-9]+", "_", str(name).lower()).strip("_")


def mcp_label(name):
    label = re.sub(r"^(claude[._ ]ai[ _]|plugin[:_])", "", str(name), flags=re.I)
    return label.replace("_", " ").replace(":", " ").strip() or str(name)


TEMP_ROOTS = ("/tmp/", "/private/tmp/", "/var/tmp/", "/var/folders/", "/private/var/folders/")


def is_temp_dir(path):
    """True for working directories inside the system's temporary folders."""
    probe = path.replace("\\", "/").rstrip("/") + "/"
    if probe.startswith(TEMP_ROOTS) or "/appdata/local/temp/" in probe.lower():
        return True
    tmp = os.environ.get("TMPDIR")
    return bool(tmp) and len(tmp) > 4 and probe.startswith(tmp.rstrip("/") + "/")


class ProjectResolver:
    """Maps a working directory to a stable project (its git root if any)."""

    def __init__(self, home):
        self.home = os.path.normpath(home)
        self.cache = {}

    def resolve(self, cwd):
        if not cwd:
            return None
        hit = self.cache.get(cwd)
        if hit is not None:
            return hit
        path = os.path.normpath(cwd)
        marker = os.sep + ".claude" + os.sep + "worktrees" + os.sep
        if marker in path:
            path = path.split(marker)[0]
        wt = os.sep + ".worktrees" + os.sep
        if wt in path:
            path = path.split(wt)[0]
        if is_temp_dir(cwd):
            result = {"key": "(scratch)", "name": "scratch & temp folders", "root": None, "temp": True}
        elif path == self.home:
            result = {"key": path, "name": "~ (home folder)", "root": None, "temp": False}
        else:
            root = None
            probe = path
            while probe and probe != os.path.dirname(probe) and probe != self.home:
                if os.path.exists(os.path.join(probe, ".git")):
                    root = probe
                    break
                probe = os.path.dirname(probe)
            base = root or path
            result = {"key": base, "name": os.path.basename(base) or base, "root": root, "temp": False}
        self.cache[cwd] = result
        return result


NOISE_FILE = re.compile(
    r"(^|/)(node_modules|dist|build|vendor|\.next|out|coverage|target)/|"
    r"(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|bun\.lockb?|Cargo\.lock|poetry\.lock|uv\.lock|composer\.lock)$|"
    r"\.(min\.js|min\.css|map|svg|lock|snap|glb|gltf|obj|csv|json)$"
)


def git_stats(root, start_ts, end_ts):
    """The user's own commits and line changes in [start, end] for one repository.

    Commits by other people (teammates, upstream) are left out: the author must
    match the repository's configured user.email, or user.name if no email is set.
    """
    fmt = "--format=%x01%at%x02%an%x02%(trailers:key=Co-Authored-By,valueonly,separator=%x03)"
    try:
        me = ""
        for key in ("user.email", "user.name"):
            me = subprocess.run(["git", "-C", root, "config", key], capture_output=True, text=True,
                                timeout=10, errors="replace").stdout.strip()
            if me:
                break
        cmd = ["git", "-C", root, "log", "--no-merges", "--numstat", fmt,
               "--since=%d" % int(start_ts), "--until=%d" % int(end_ts)]
        if me:
            cmd += ["--fixed-strings", "--author=" + me]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=45, errors="replace").stdout
        first = subprocess.run(
            ["git", "-C", root, "log", "--reverse", "--format=%at", "--max-parents=0"],
            capture_output=True, text=True, timeout=20,
        ).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return None
    commits = with_claude = added = removed = 0
    days = set()
    for chunk in out.split("\x01")[1:]:
        header, _, body = chunk.partition("\n")
        parts = header.split("\x02")
        commits += 1
        if len(parts) > 2 and re.search(r"claude|anthropic", parts[2], re.I):
            with_claude += 1
        try:
            days.add(datetime.fromtimestamp(int(parts[0])).strftime("%Y-%m-%d"))
        except (ValueError, OSError):
            pass
        for row in body.splitlines():
            cols = row.split("\t")
            if len(cols) != 3 or cols[0] == "-" or NOISE_FILE.search(cols[2]):
                continue
            try:
                added += int(cols[0])
                removed += int(cols[1])
            except ValueError:
                pass
    born = None
    try:
        born = min(int(x) for x in first) if first else None
    except ValueError:
        pass
    return {"commits": commits, "claude_commits": with_claude, "lines_added": added,
            "lines_removed": removed, "commit_days": len(days), "born_ts": born}


# --------------------------------------------------------------------------
# Prompt text analysis (opt-out with --no-prompt-text)
# --------------------------------------------------------------------------

STOPWORDS = set("""
a about after again all also am an and any are as at be because been before being but by can could did do does doing
done down each else even for from get go going got had has have having he her here him his how i if in into is it its
just let like make me more most my need no not now of off on once one only or other our out over please really same see
she should so some still such than that the their them then there these they this those to too up us use very want was
we were what when where which while who why will with would you your yes ok okay thanks thank also maybe well
aber alle allem allen als also am an auch auf aus bei beim bin bis bist bitte da damit dann das dass dein deine dem den
denn der des die dies diese diesem diesen dieser dir doch dort du durch ein eine einem einen einer eines einfach einmal
er erst es etwas euch für gegen geht gibt habe haben hat hier ich ihm ihn ihr im immer in ins ist ja jetzt kann kein
keine können machen mal man mehr mein meine mich mir mit muss nach nicht noch nun nur ob oder ohne schon sein sehr sich
sie sind so soll sollte über um und uns unter vom von vor war was weil wenn wer werden wie wieder will wir wird wo zu zum
zur danke okay bzw etc dabei dazu gerne nein mach bau gib zeig nimm lass wäre hätte würde alles kannst möchte will soll
que de la el en los las un una por con para es lo se del al le les des et est pour dans une sur pas plus
""".split())

RE_WORD = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ0-9_'’-]*")
RE_PASTED = re.compile(r"<pasted_content.*?</pasted_content>|<system-reminder>.*?</system-reminder>"
                       r"|\[Pasted text #\d+[^\]]*\]|\[Image #\d+\]|```.*?```", re.S)
RE_PLEASE = re.compile(r"\b(please|pls|plz|bitte|por favor|s'il (?:vous|te) pla[iî]t)\b", re.I)
RE_THANKS = re.compile(r"\b(thanks|thank you|thx|danke|dankeschön|vielen dank|gracias|merci)\b", re.I)
GERMAN_HINT = set("und der die das ich nicht ist ein eine mit auf für auch bitte wie wir noch".split())
ENGLISH_HINT = set("the and is to of that this for with you it not can please what how are".split())


def clean_prompt(text):
    return RE_PASTED.sub(" ", text).strip()


def excerpt(text, limit=160):
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def analyse_prompts(prompts, keep_text):
    """Aggregate statistics over the human prompts (list of dicts with 'text')."""
    lengths = []
    words = Counter()
    repeated = Counter()
    please = thanks = questions = german = english = 0
    longest = shortest = None
    for p in prompts:
        text = clean_prompt(p["text"])
        tokens = RE_WORD.findall(text)
        n = len(tokens)
        lengths.append(n)
        if n == 0:
            continue
        lower = [t.lower() for t in tokens]
        words.update(w for w in lower if len(w) > 3 and w not in STOPWORDS and not w.isdigit())
        german += sum(1 for w in lower if w in GERMAN_HINT)
        english += sum(1 for w in lower if w in ENGLISH_HINT)
        please += 1 if RE_PLEASE.search(text) else 0
        thanks += 1 if RE_THANKS.search(text) else 0
        questions += 1 if "?" in text else 0
        if n <= 4 and len(text) <= 32:
            repeated[" ".join(lower).strip(" .!")] += 1
        if longest is None or n > longest[0]:
            longest = (n, text, p["ts"])
        if shortest is None or n < shortest[0]:
            shortest = (n, text, p["ts"])
    count = len(lengths)
    lengths.sort()
    result = {
        "count": count,
        "words_total": sum(lengths),
        "words_avg": round(sum(lengths) / count, 1) if count else 0,
        "words_median": lengths[count // 2] if count else 0,
        "please": please,
        "thanks": thanks,
        "polite_share": round((please + thanks) / count, 3) if count else 0,
        "question_share": round(questions / count, 3) if count else 0,
        "language": ("de" if german > english * 1.2 else "en" if english > german * 1.2 else "mixed")
                    if german + english > 20 else "unknown",
        "one_word_prompts": sum(1 for n in lengths if n == 1),
        "longest_words": longest[0] if longest else 0,
    }
    if keep_text:
        result["top_words"] = [{"word": w, "count": c} for w, c in words.most_common(25)]
        result["top_repeated"] = [{"text": t, "count": c} for t, c in repeated.most_common(8) if c > 1 and t]
        if longest:
            result["longest_excerpt"] = excerpt(longest[1], 200)
        if shortest:
            result["shortest_text"] = excerpt(shortest[1], 60)
    return result


# --------------------------------------------------------------------------
# Time helpers
# --------------------------------------------------------------------------


def active_seconds(stamps, gap=IDLE_GAP_S):
    """Sum of the gaps between consecutive events that are shorter than `gap`."""
    total = 0.0
    prev = None
    for t in stamps:
        if prev is not None:
            delta = t - prev
            if 0 < delta <= gap:
                total += delta
        prev = t
    return total


def intervals(stamps, gap=PARALLEL_GAP_S):
    """Collapse sorted timestamps into [start, end] stretches of activity."""
    out = []
    start = prev = None
    for t in stamps:
        if start is None:
            start = prev = t
        elif t - prev > gap:
            out.append((start, prev))
            start = prev = t
        else:
            prev = t
    if start is not None:
        out.append((start, prev))
    return out


def peak_overlap(all_intervals):
    """Largest number of intervals open at the same moment, and when."""
    events = []
    for a, b in all_intervals:
        events.append((a, 1))
        events.append((b + 1, -1))
    events.sort()
    best = cur = 0
    when = None
    for t, delta in events:
        cur += delta
        if cur > best:
            best, when = cur, t
    return best, when


def day_key(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def pretty_date(ts):
    return datetime.fromtimestamp(ts).strftime("%b %-d") if os.name != "nt" else \
        datetime.fromtimestamp(ts).strftime("%b %d").replace(" 0", " ")


def clock(ts):
    return datetime.fromtimestamp(ts).strftime("%H:%M")


MODEL_FAMILIES = ("fable", "mythos", "opus", "sonnet", "haiku")


def model_label(model_id):
    """'claude-opus-5-5-20261001' -> 'Opus 5.5'. Unknown ids pass through."""
    m = re.match(r"(?:.*\.)?claude-(?:(\d+)-(\d+)?-?)?([a-z]+)-?(\d+)?-?(\d{1,2}(?!\d))?(?:-?\d{6,})?",
                 model_id or "")
    if not m:
        return model_id or "unknown"
    old_major, old_minor, family, major, minor = m.groups()
    if family not in MODEL_FAMILIES:
        return model_id
    major = major or old_major
    minor = minor if major != old_major or minor else old_minor
    if major and len(major) > 2:      # a date suffix, not a version
        major, minor = old_major, old_minor
    version = ".".join(x for x in (major, minor) if x)
    return (family.capitalize() + " " + version).strip()


# --------------------------------------------------------------------------
# Archetype
# --------------------------------------------------------------------------

ARCHETYPES = {
    "orchestrator": "The Orchestrator",
    "night_owl": "The Night Owl",
    "early_bird": "The Early Bird",
    "marathoner": "The Marathoner",
    "juggler": "The Juggler",
    "toolsmith": "The Toolsmith",
    "delegator": "The Delegator",
    "conversationalist": "The Conversationalist",
    "shipper": "The Shipper",
}


def soft(value, strong):
    """0..1 score: 0.5 when `value` reaches the level that counts as strong."""
    if strong <= 0 or value <= 0:
        return 0.0
    ratio = value / strong
    return ratio / (1.0 + ratio)


def pick_archetype(s):
    """Score each archetype 0..1 from the finished stats; highest wins."""
    t = s["totals"]
    prompts = max(1, t["prompts"])
    sub = s["subagents"]
    tools_per_prompt = s["tools"]["total"] / prompts
    scores = {
        "orchestrator": (soft(sub["token_share"], 0.25) * soft(sub["spawned"], 40)
                         * soft(sub["peak_parallel"], 4)) ** (1 / 3),
        "night_owl": soft(s["activity"]["night_share"], 0.15),
        "early_bird": soft(s["activity"]["early_share"], 0.15),
        "marathoner": (soft(s["sessions"]["longest_run_minutes"], 60)
                       * soft(t["active_hours"], 60)) ** 0.5,
        "juggler": soft(t["projects"], 8),
        "toolsmith": (soft(s["mcp"]["servers_used"], 5) * soft(s["skills"]["distinct"], 8)) ** 0.5,
        "delegator": soft(tools_per_prompt, 40),
        "conversationalist": soft(prompts / max(1, t["sessions_human"]), 30)
                             * (1.0 - soft(tools_per_prompt, 15)),
        "shipper": soft(s["git"]["commits"], 150),
    }
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    return {
        "id": ranked[0][0],
        "name": ARCHETYPES[ranked[0][0]],
        "runner_up_id": ranked[1][0],
        "runner_up": ARCHETYPES[ranked[1][0]],
        "scores": {k: round(v, 2) for k, v in ranked},
    }


# --------------------------------------------------------------------------
# Pass 2: merge everything into the stats document
# --------------------------------------------------------------------------


def read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def history_days(claude_dir, start_ts, end_ts):
    """Prompt counts per day from history.jsonl: an independent cross-check."""
    days = Counter()
    path = os.path.join(claude_dir, "history.jsonl")
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                try:
                    d = json.loads(raw)
                except ValueError:
                    continue
                ts = parse_ts(d.get("timestamp"))
                text = d.get("display") or ""
                if ts and start_ts <= ts <= end_ts and text and not text.startswith("/"):
                    days[day_key(ts)] += 1
    except OSError:
        return None
    return days


def build_stats(results, args, start_ts, end_ts, claude_dir):
    home = os.path.expanduser("~")
    resolver = ProjectResolver(home)
    in_window = lambda ts: ts is not None and start_ts <= ts <= end_ts  # noqa: E731

    seen_msgs = set()
    seen_prompts = set()
    seen_marks = set()

    tokens = Counter()
    by_model = defaultdict(Counter)
    day_tokens = Counter()
    day_prompts = Counter()
    day_sessions = defaultdict(set)
    by_hour = [0] * 24
    by_weekday = [0] * 7
    matrix = [[0] * 24 for _ in range(7)]
    claude_hour = [0] * 24
    tools = Counter()
    bash = Counter()
    exts = Counter()
    lines_added = lines_removed = files_written = 0
    skills = Counter()
    mcp_calls = Counter()
    mcp_tools = Counter()
    mcp_connected = set()
    mcp_names = {}
    agent_types = Counter()
    agent_models = Counter()
    effort = Counter()
    modes = Counter()
    sources = Counter()
    slash = Counter()
    misc = Counter()
    phrases = Counter()
    claude_chars = 0
    claude_ts = []
    web_requests = 0
    assistant_messages = 0

    proj = defaultdict(lambda: {"prompts": 0, "tokens": 0, "sessions": set(), "stamps": [],
                                "tool_calls": 0, "name": None, "root": None, "temp": False})
    sessions = {}          # sid -> aggregate for main sessions
    session_skills = defaultdict(set)
    session_mcp = defaultdict(set)
    human_prompts = []
    all_turns = []
    compactions = []
    main_stamps = []
    all_stamps = []
    sub_stamps = defaultdict(list)   # parent session id -> subagent activity
    agent_stamps = 0.0
    agent_intervals = []
    sub_tokens = 0
    sub_files = 0

    for r in results:
        if not r:
            continue
        sid = r["info"]["sid"] or os.path.basename(r["path"])
        pinfo = resolver.resolve(r["info"]["cwd"]) or {"key": "(unknown)", "name": "unknown", "root": None, "temp": False}
        stamps = [t for t in r["stamps"] if start_ts <= t <= end_ts]
        if not stamps and not any(in_window(m["ts"]) for m in r["msgs"].values()):
            continue
        file_tokens = 0
        file_tools = 0

        for mid, m in r["msgs"].items():
            if mid in seen_msgs or not in_window(m["ts"]):
                continue
            seen_msgs.add(mid)
            assistant_messages += 1
            total = m["in"] + m["out"] + m["cr"] + m["cw"]
            tokens["input"] += m["in"]
            tokens["output"] += m["out"]
            tokens["cache_read"] += m["cr"]
            tokens["cache_write"] += m["cw"]
            bm = by_model[m["model"]]
            bm["total"] += total
            bm["output"] += m["out"]
            bm["messages"] += 1
            file_tokens += total
            web_requests += m["web"]
            day_tokens[day_key(m["ts"])] += total
            claude_hour[datetime.fromtimestamp(m["ts"]).hour] += 1
            claude_ts.append(m["ts"])
            if m["effort"]:
                effort[m["effort"]] += 1
            if not m["side"]:
                claude_chars += m["chars"]
                phrases["absolutely_right"] += m["abs"]
                phrases["right"] += m["right"]
                phrases["sorry"] += m["sorry"]
            for name, detail in m["tools"].values():
                tools[name] += 1
                file_tools += 1
                if name == "Skill" and detail:
                    skills[str(detail)] += 1
                    session_skills[sid].add(str(detail))
                elif name in ("Agent", "Task") and detail:
                    agent_types[str(detail[0])] += 1
                    if detail[1]:
                        agent_models[str(detail[1])] += 1
                elif name == "Bash" and detail:
                    bash[detail] += 1
                elif name in ("Write", "Edit", "MultiEdit", "NotebookEdit") and detail:
                    if detail[0]:
                        exts[detail[0]] += 1
                    lines_added += detail[1]
                    lines_removed += detail[2]
                    files_written += 1 if name == "Write" else 0
                elif name.startswith("mcp__"):
                    parts = name.split("__")
                    raw = parts[1] if len(parts) > 2 else name
                    server = mcp_key(raw)
                    mcp_names.setdefault(server, mcp_label(raw))
                    mcp_calls[server] += 1
                    mcp_tools[mcp_label(raw) + " · " + "__".join(parts[2:])] += 1
                    session_mcp[sid].add(server)

        p = proj[pinfo["key"]]
        p["name"], p["root"], p["temp"] = pinfo["name"], pinfo["root"], pinfo["temp"]
        p["tokens"] += file_tokens
        p["tool_calls"] += file_tools

        all_stamps.extend(stamps)
        if r["sub"]:
            sub_files += 1
            sub_tokens += file_tokens
            agent_stamps += active_seconds(stamps)
            agent_intervals.extend(intervals(stamps))
            parent = os.path.basename(os.path.dirname(os.path.dirname(r["path"])))
            sub_stamps[parent].extend(stamps)
            continue

        agent_stamps += active_seconds(stamps)
        agent_intervals.extend(intervals(stamps))
        main_stamps.extend(stamps)
        p["stamps"].extend(stamps)
        for raw in r["mcp"]:
            mcp_connected.add(mcp_key(raw))
            if " " in raw or mcp_key(raw) not in mcp_names:   # prefer the readable spelling
                mcp_names[mcp_key(raw)] = mcp_label(raw)
        s = sessions.setdefault(sid, {"prompts": 0, "tokens": 0, "stamps": [], "title": None,
                                      "prompt_ts": [],
                                      "project": pinfo["name"], "entry": r["info"]["entry"],
                                      "temp": pinfo["temp"], "tool_calls": 0})
        s["tokens"] += file_tokens
        s["tool_calls"] += file_tools
        s["stamps"].extend(stamps)
        s["title"] = r["info"]["title"] or s["title"]
        for k, v in r["counts"].items():
            misc[k] += v
        misc["api_errors"] += sum(1 for ts in r["api_errors"] if in_window(ts))

        for uid, pr in r["prompts"].items():
            if uid in seen_prompts or not in_window(pr["ts"]):
                continue
            seen_prompts.add(uid)
            local = datetime.fromtimestamp(pr["ts"])
            by_hour[local.hour] += 1
            by_weekday[local.weekday()] += 1
            matrix[local.weekday()][local.hour] += 1
            dk = local.strftime("%Y-%m-%d")
            day_prompts[dk] += 1
            day_sessions[dk].add(sid)
            sources[pr["source"]] += 1
            if pr.get("mode"):
                modes[pr["mode"]] += 1
            misc["images_pasted"] += pr["img"]
            s["prompts"] += 1
            s["prompt_ts"].append(pr["ts"])
            p["prompts"] += 1
            p["sessions"].add(sid)
            human_prompts.append({"ts": pr["ts"], "text": pr["text"], "sid": sid, "project": pinfo["name"]})

        for uid, (kind, ts) in r["marks"].items():
            if uid in seen_marks or not in_window(ts):
                continue
            seen_marks.add(uid)
            if kind.startswith("slash:"):
                slash[kind[6:]] += 1
            else:
                misc[kind] += 1

        for ts, dur, count in r["turns"]:
            if in_window(ts):
                all_turns.append({"ts": ts, "ms": dur, "messages": count, "sid": sid})
        for ts, trigger, pre in r["compactions"]:
            if in_window(ts):
                compactions.append((ts, trigger, pre))

    # ---- sessions -------------------------------------------------------
    human_sessions = {k: v for k, v in sessions.items() if v["prompts"] > 0}
    headless = {k: v for k, v in sessions.items() if v["prompts"] == 0}
    for s in sessions.values():
        s["stamps"].sort()
        s["active_s"] = active_seconds(s["stamps"])
    main_stamps.sort()
    all_stamps.sort()
    active_total = active_seconds(all_stamps)
    peak_n, peak_ts = peak_overlap(agent_intervals)

    # Longest stretch Claude kept working on a single prompt (subagents included,
    # pauses over five minutes not counted).
    longest_run = None
    for sid, s in human_sessions.items():
        merged = sorted(s["stamps"] + sub_stamps.get(sid, [])) if sid in sub_stamps else s["stamps"]
        cuts = sorted(s["prompt_ts"])
        for i, begin in enumerate(cuts):
            finish = cuts[i + 1] if i + 1 < len(cuts) else float("inf")
            lo = bisect.bisect_left(merged, begin)
            hi = bisect.bisect_left(merged, finish)
            worked = active_seconds(merged[lo:hi])
            if longest_run is None or worked > longest_run["seconds"]:
                longest_run = {"seconds": worked, "ts": begin, "sid": sid}

    def session_card(sid):
        s = sessions[sid]
        return {
            "title": s["title"] if args.prompt_text else None,
            "project": s["project"],
            "date": pretty_date(s["stamps"][0]) if s["stamps"] else None,
            "prompts": s["prompts"],
            "tokens": s["tokens"],
            "active_minutes": round(s["active_s"] / 60),
            "tool_calls": s["tool_calls"],
        }

    longest_sid = max(human_sessions, key=lambda k: human_sessions[k]["active_s"], default=None)
    biggest_sid = max(human_sessions, key=lambda k: human_sessions[k]["tokens"], default=None)

    # ---- days -----------------------------------------------------------
    day_list = []
    cursor = datetime.fromtimestamp(start_ts).replace(hour=12, minute=0, second=0, microsecond=0)
    end_day = datetime.fromtimestamp(end_ts)
    day_active = Counter()
    prev = None
    for t in all_stamps:
        if prev is not None and 0 < t - prev <= IDLE_GAP_S:
            day_active[day_key(t)] += t - prev
        prev = t
    while cursor.date() <= end_day.date():
        dk = cursor.strftime("%Y-%m-%d")
        day_list.append({
            "date": dk,
            "label": pretty_date(cursor.timestamp()),
            "weekday": cursor.weekday(),
            "prompts": day_prompts.get(dk, 0),
            "tokens": day_tokens.get(dk, 0),
            "sessions": len(day_sessions.get(dk, ())),
            "active_minutes": round(day_active.get(dk, 0) / 60),
        })
        cursor += timedelta(days=1)
    active_days = [d for d in day_list if d["prompts"] > 0 or d["tokens"] > 0]
    streak = best_streak = 0
    for d in day_list:
        streak = streak + 1 if (d["prompts"] > 0 or d["tokens"] > 0) else 0
        best_streak = max(best_streak, streak)
    busiest = max(day_list, key=lambda d: (d["tokens"], d["prompts"]), default=None)
    busiest_prompts = max(day_list, key=lambda d: d["prompts"], default=None)

    # Where one day ends and the next begins: the quietest two hours of the clock.
    quiet = min(range(24), key=lambda h: (by_hour[h] + by_hour[(h + 1) % 24], abs(((h + 1) % 24) - 4)))
    boundary = (quiet + 1) % 24

    def since_boundary(ts):
        local = datetime.fromtimestamp(ts)
        return (local.hour * 60 + local.minute - boundary * 60) % 1440

    night_hours = [h % 24 for h in range(22, 22 + ((boundary - 22) % 24))] if boundary != 22 else []
    if len(night_hours) > 9:          # an unusual rhythm: fall back to the plain definition
        night_hours = [22, 23, 0, 1, 2, 3]
    early_hours = [h for h in range(24) if h not in night_hours and (h - boundary) % 24 < 5 and h < 8]
    latest = max(human_prompts, key=lambda p: since_boundary(p["ts"]), default=None)
    last_prompt = latest          # the plain extremes of the day, whatever the hour
    first_prompt = min(human_prompts, key=lambda p: since_boundary(p["ts"]), default=None)
    if latest and datetime.fromtimestamp(latest["ts"]).hour not in night_hours:
        latest = None
    earliest = min(human_prompts, key=lambda p: since_boundary(p["ts"]), default=None)
    if earliest and datetime.fromtimestamp(earliest["ts"]).hour not in early_hours:
        earliest = None
    peak_hour = max(range(24), key=lambda h: by_hour[h]) if human_prompts else None
    weekend = by_weekday[5] + by_weekday[6]

    # ---- projects and git -----------------------------------------------
    merged_projects = {}
    for p in proj.values():
        if p["temp"] or (p["prompts"] == 0 and p["tokens"] == 0):
            continue
        m = merged_projects.setdefault((p["name"] or "?").lower(), {
            "name": p["name"], "prompts": 0, "tokens": 0, "tool_calls": 0,
            "sessions": set(), "stamps": [], "roots": set()})
        m["prompts"] += p["prompts"]
        m["tokens"] += p["tokens"]
        m["tool_calls"] += p["tool_calls"]
        m["sessions"] |= p["sessions"]
        m["stamps"].extend(p["stamps"])
        if p["root"]:
            m["roots"].add(p["root"])
    project_rows = []
    git_total = Counter()
    git_keys = ("commits", "claude_commits", "lines_added", "lines_removed")
    for m in merged_projects.values():
        row = {"name": m["name"], "prompts": m["prompts"], "sessions": len(m["sessions"]),
               "tokens": m["tokens"], "tool_calls": m["tool_calls"],
               "active_hours": round(active_seconds(sorted(m["stamps"])) / 3600, 1),
               "is_git": bool(m["roots"])}
        if m["roots"] and not args.no_git:
            born = []
            for root in sorted(m["roots"]):
                g = git_stats(root, start_ts, end_ts)
                if not g:
                    continue
                for k in git_keys:
                    row[k] = row.get(k, 0) + g[k]
                if g["born_ts"]:
                    born.append(g["born_ts"])
            if "commits" in row:
                row["born_in_period"] = bool(born and start_ts <= min(born) <= end_ts)
                for k in git_keys:
                    git_total[k] += row[k]
                git_total["repos"] += 1 if row["commits"] else 0
                git_total["born"] += 1 if row["born_in_period"] else 0
        project_rows.append(row)
    project_rows.sort(key=lambda r: (r["prompts"], r["tokens"]), reverse=True)
    human_projects = [r for r in project_rows if r["prompts"] > 0]

    # ---- tokens ---------------------------------------------------------
    total_tokens = sum(tokens.values())
    models = []
    for mid, c in sorted(by_model.items(), key=lambda kv: kv[1]["total"], reverse=True):
        models.append({"id": mid, "label": model_label(mid), "tokens": c["total"], "output": c["output"],
                       "messages": c["messages"],
                       "share": round(c["total"] / total_tokens, 4) if total_tokens else 0,
                       "message_share": round(c["messages"] / assistant_messages, 4) if assistant_messages else 0})
    words_written = round(tokens["output"] * WORDS_PER_TOKEN)

    # ---- skills / mcp / subagents ---------------------------------------
    n_human = max(1, len(human_sessions))
    human_ids = set(human_sessions)
    mcp_used = sorted(mcp_calls, key=mcp_calls.get, reverse=True)
    connected = sorted(mcp_connected | set(mcp_used))
    mcp_name = lambda k: mcp_names.get(k, k)  # noqa: E731
    spawned = sum(agent_types.values())

    prompt_stats = analyse_prompts(human_prompts, args.prompt_text)

    # How much of Claude's work happened with nobody at the keyboard?
    prompt_times = sorted(p["ts"] for p in human_prompts)
    unattended = 0
    for ts in claude_ts:
        i = bisect.bisect_right(prompt_times, ts) - 1
        if i < 0 or ts - prompt_times[i] > UNATTENDED_AFTER_S:
            unattended += 1
    quiet_hours = [h for h in range(24) if by_hour[h] == 0]
    turn_ms = sorted(t["ms"] for t in all_turns)
    tool_total = sum(tools.values())

    stats = {
        "meta": {
            "schema": SCHEMA_VERSION,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "period": {
                "days": len(day_list),
                "start": day_list[0]["date"] if day_list else None,
                "end": day_list[-1]["date"] if day_list else None,
                "label": "%s – %s" % (pretty_date(start_ts), datetime.fromtimestamp(end_ts).strftime(
                    "%b %-d, %Y" if os.name != "nt" else "%b %d, %Y")),
                "year": datetime.fromtimestamp(end_ts).year,
            },
            "prompt_text_included": bool(args.prompt_text),
            "files_read": len([r for r in results if r]),
        },
        "totals": {
            "sessions": len(sessions),
            "sessions_human": len(human_sessions),
            "sessions_headless": len(headless),
            "prompts": len(human_prompts),
            "assistant_messages": assistant_messages,
            "tool_calls": tool_total,
            "tokens": total_tokens,
            "active_hours": round(active_total / 3600, 1),
            "agent_hours": round(agent_stamps / 3600, 1),
            "active_days": len(active_days),
            "projects": len(human_projects),
            "longest_streak_days": best_streak,
        },
        "tokens": {
            "total": total_tokens,
            "input": tokens["input"],
            "output": tokens["output"],
            "cache_read": tokens["cache_read"],
            "cache_write": tokens["cache_write"],
            "fresh": tokens["input"] + tokens["output"] + tokens["cache_write"],
            "cache_read_share": round(tokens["cache_read"] / total_tokens, 4) if total_tokens else 0,
            "per_active_day": round(total_tokens / max(1, len(active_days))),
            "per_prompt": round(total_tokens / max(1, len(human_prompts))),
            "words_written": words_written,
            "novels_written": round(words_written / WORDS_PER_NOVEL),
            "wikipedias": round(total_tokens * WORDS_PER_TOKEN / WORDS_IN_ENGLISH_WIKIPEDIA, 1),
            "claude_reply_chars": claude_chars,
            "web_requests": web_requests,
        },
        "models": {"count": len(models), "list": models,
                   "top": models[0]["label"] if models else None},
        "activity": {
            "days": day_list,
            "by_hour": by_hour,
            "by_weekday": by_weekday,
            "matrix": matrix,
            "claude_by_hour": claude_hour,
            "peak_hour": peak_hour,
            "weekend_share": round(weekend / max(1, len(human_prompts)), 3),
            "night_share": round(sum(by_hour[h] for h in night_hours) / max(1, len(human_prompts)), 3),
            "early_share": round(sum(by_hour[h] for h in early_hours) / max(1, len(human_prompts)), 3),
            "day_starts_at_hour": boundary,
            "first_prompt": first_prompt and {"time": clock(first_prompt["ts"]),
                                              "date": pretty_date(first_prompt["ts"])},
            "last_prompt": last_prompt and {"time": clock(last_prompt["ts"]),
                                            "date": pretty_date(last_prompt["ts"])},
            "busiest_day": busiest and {k: busiest[k] for k in ("date", "label", "prompts", "tokens", "active_minutes")},
            "most_prompts_day": busiest_prompts and {k: busiest_prompts[k] for k in ("date", "label", "prompts")},
            "latest_night": latest and {"time": clock(latest["ts"]), "date": pretty_date(latest["ts"]),
                                        "project": latest["project"]},
            "earliest_morning": earliest and {"time": clock(earliest["ts"]), "date": pretty_date(earliest["ts"]),
                                              "project": earliest["project"]},
        },
        "sessions": {
            "avg_prompts": round(len(human_prompts) / n_human, 1),
            "avg_active_minutes": round(sum(s["active_s"] for s in human_sessions.values()) / n_human / 60),
            "longest": longest_sid and session_card(longest_sid),
            "biggest": biggest_sid and session_card(biggest_sid),
            "turns": len(all_turns),
            "turn_median_seconds": round(turn_ms[len(turn_ms) // 2] / 1000) if turn_ms else 0,
            "longest_run_minutes": round(longest_run["seconds"] / 60) if longest_run else 0,
            "longest_run": longest_run and {
                "minutes": round(longest_run["seconds"] / 60),
                "date": pretty_date(longest_run["ts"]),
                "started_at": clock(longest_run["ts"]),
                "project": sessions[longest_run["sid"]]["project"],
                "title": sessions[longest_run["sid"]]["title"] if args.prompt_text else None,
            },
            "compactions": len(compactions),
            "biggest_context_tokens": max((c[2] for c in compactions), default=0),
        },
        "projects": {
            "count": len(human_projects),
            "list": project_rows[:40],
            "top": human_projects[0]["name"] if human_projects else None,
            "top_share": round(human_projects[0]["prompts"] / max(1, len(human_prompts)), 3) if human_projects else 0,
        },
        "git": {
            "available": not args.no_git and git_total["repos"] > 0,
            "repos": git_total["repos"],
            "commits": git_total["commits"],
            "claude_commits": git_total["claude_commits"],
            "claude_share": round(git_total["claude_commits"] / git_total["commits"], 3) if git_total["commits"] else 0,
            "lines_added": git_total["lines_added"],
            "lines_removed": git_total["lines_removed"],
            "projects_born": git_total["born"],
        },
        "tools": {
            "total": tool_total,
            "distinct": len(tools),
            "per_prompt": round(tool_total / max(1, len(human_prompts)), 1),
            "top": [{"name": n, "count": c} for n, c in tools.most_common(12)],
            "bash_top": [{"name": n, "count": c} for n, c in bash.most_common(10)],
            "bash_total": tools.get("Bash", 0),
            "file_types": [{"ext": e, "count": c} for e, c in exts.most_common(10)],
            "edits": sum(tools.get(n, 0) for n in ("Edit", "MultiEdit", "Write", "NotebookEdit")),
            "files_created": files_written,
            "lines_written": lines_added,
            "lines_replaced": lines_removed,
        },
        "skills": {
            "invocations": sum(skills.values()),
            "distinct": len(skills),
            "top": [{"name": n, "count": c} for n, c in skills.most_common(10)],
            "avg_per_session": round(sum(len(v) for k, v in session_skills.items() if k in human_ids) / n_human, 2),
            "sessions_with_skill_share": round(
                sum(1 for k in human_ids if session_skills.get(k)) / n_human, 3),
        },
        "mcp": {
            "servers_connected": len(connected),
            "servers_used": len(mcp_used),
            "servers_unused": [mcp_name(s) for s in connected if s not in mcp_calls][:30],
            "calls": sum(mcp_calls.values()),
            "top": [{"name": mcp_name(n), "count": mcp_calls[n]} for n in mcp_used[:10]],
            "top_tools": [{"name": n, "count": c} for n, c in mcp_tools.most_common(5)],
            "avg_per_session": round(sum(len(v) for k, v in session_mcp.items() if k in human_ids) / n_human, 2),
            "sessions_with_mcp_share": round(
                sum(1 for k in human_ids if session_mcp.get(k)) / n_human, 3),
        },
        "subagents": {
            "spawned": spawned,
            "transcripts": sub_files,
            "tokens": sub_tokens,
            "token_share": round(sub_tokens / total_tokens, 4) if total_tokens else 0,
            "types": [{"name": n, "count": c} for n, c in agent_types.most_common(8)],
            "distinct_types": len(agent_types),
            "models": [{"name": n, "count": c} for n, c in agent_models.most_common(5)],
            "peak_parallel": peak_n,
            "peak_parallel_when": peak_ts and {"date": pretty_date(peak_ts), "time": clock(peak_ts)},
            "leverage": round(agent_stamps / active_total, 1) if active_total else 0,
        },
        "prompts": prompt_stats,
        "claude": {
            "absolutely_right": phrases["absolutely_right"],
            "right": phrases["right"],
            "sorry": phrases["sorry"],
            "unattended_share": round(unattended / len(claude_ts), 3) if claude_ts else 0,
            "unattended_after_minutes": UNATTENDED_AFTER_S // 60,
            "quiet_hours": quiet_hours,
            "messages_in_your_quiet_hours": sum(claude_hour[h] for h in quiet_hours),
        },
        "friction": {
            "interrupts": misc["interrupt"],
            "tool_errors": misc["tool_error"],
            "usage_limit_hits": misc["usage_limit"],
            "refusals": misc["refusal"],
            "api_errors": misc["api_errors"],
        },
        "habits": {
            "permission_modes": dict(modes.most_common()),
            "effort": dict(effort.most_common()),
            "prompt_sources": dict(sources.most_common()),
            "slash_commands": [{"name": n, "count": c} for n, c in slash.most_common(10)],
            "mid_turn_prompts": sources["mid_turn"],
            "mid_turn_share": round(sources["mid_turn"] / max(1, len(human_prompts)), 3),
            "bang_commands": misc["bang"],
            "images_pasted": misc["images_pasted"],
        },
    }
    stats["archetype"] = pick_archetype(stats)
    return stats


def coverage_report(stats, claude_dir, start_ts, end_ts, retention):
    """Is the transcript data complete for the whole period?

    history.jsonl is never cleaned up, so every day that has prompts there
    should also have prompts in the transcripts.
    """
    hist = history_days(claude_dir, start_ts, end_ts)
    report = {"retention_days": retention, "complete": True, "missing_days": [], "checked": hist is not None}
    if hist is None:
        return report
    have = {d["date"]: d["prompts"] for d in stats["activity"]["days"]}
    missing = sorted(day for day, n in hist.items() if n >= 3 and have.get(day, 0) == 0)
    report["missing_days"] = missing
    report["complete"] = not missing
    report["history_prompts"] = sum(hist.values())
    report["transcript_prompts"] = stats["totals"]["prompts"]
    return report


def main(argv=None):
    ap = argparse.ArgumentParser(description="Collect Claude Code usage statistics for a recap.")
    ap.add_argument("--claude-dir", default=os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join("~", ".claude"),
                    help="Claude Code data directory (default: ~/.claude)")
    ap.add_argument("--days", type=int, default=30, help="length of the period, counting today (default: 30)")
    ap.add_argument("--until", help="last day of the period, YYYY-MM-DD (default: today)")
    ap.add_argument("--out", default="stats.json", help="where to write the result")
    ap.add_argument("--no-prompt-text", dest="prompt_text", action="store_false",
                    help="do not keep any words, excerpts or session titles from your prompts")
    ap.add_argument("--no-git", action="store_true", help="skip reading git history of your projects")
    ap.add_argument("--jobs", type=int, default=0, help="worker processes (default: CPU count, max 8)")
    args = ap.parse_args(argv)

    claude_dir = os.path.abspath(os.path.expanduser(args.claude_dir))
    if not os.path.isdir(os.path.join(claude_dir, "projects")):
        print("error: no Claude Code transcripts found in %s/projects.\n"
              "Pass --claude-dir if your data lives somewhere else." % claude_dir, file=sys.stderr)
        return 2

    settings = read_json(os.path.join(claude_dir, "settings.json")) or {}
    retention = settings.get("cleanupPeriodDays")
    if not isinstance(retention, int) or retention < 1:
        retention = DEFAULT_RETENTION_DAYS
    days = max(1, args.days)
    if days > retention:
        print("note: transcripts are only kept for %d days on this machine; "
              "shortening the period from %d to %d days." % (retention, days, retention), file=sys.stderr)
        days = retention

    if args.until:
        try:
            end_day = datetime.strptime(args.until, "%Y-%m-%d")
        except ValueError:
            print("error: --until must look like 2026-12-31", file=sys.stderr)
            return 2
        end_ts = end_day.replace(hour=23, minute=59, second=59).timestamp()
    else:
        end_ts = datetime.now().timestamp()
    midnight = dict(hour=0, minute=0, second=0, microsecond=0)
    start_day = datetime.fromtimestamp(end_ts).replace(**midnight) - timedelta(days=days - 1)
    oldest_kept = datetime.now().replace(**midnight) - timedelta(days=retention - 1)
    if start_day < oldest_kept:
        if datetime.fromtimestamp(end_ts) < oldest_kept:
            print("error: transcripts are only kept for %d days on this machine, so nothing is left "
                  "of a period ending on %s." % (retention, args.until), file=sys.stderr)
            return 2
        start_day = oldest_kept
        days = (datetime.fromtimestamp(end_ts).replace(**midnight) - start_day).days + 1
        print("note: transcripts are only kept for %d days on this machine; "
              "shortening the period to %d days." % (retention, days), file=sys.stderr)
    start_ts = start_day.timestamp()

    jobs = find_transcripts(claude_dir, start_ts)
    if not jobs:
        print("error: no transcripts were written in the last %d days." % days, file=sys.stderr)
        return 2
    workers = args.jobs or min(8, os.cpu_count() or 2)
    print("reading %d transcript files with %d workers ..." % (len(jobs), workers), file=sys.stderr)
    if workers > 1 and len(jobs) > 4:
        with Pool(workers) as pool:
            results = list(pool.imap_unordered(parse_file, jobs, chunksize=1))
    else:
        results = [parse_file(j) for j in jobs]
    # Main sessions before subagents, oldest first: stable de-duplication.
    results = sorted((r for r in results if r), key=lambda r: (r["sub"], r["stamps"][0] if r["stamps"] else 0))

    stats = build_stats(results, args, start_ts, end_ts, claude_dir)
    stats["meta"]["coverage"] = coverage_report(stats, claude_dir, start_ts, end_ts, retention)

    out = os.path.abspath(os.path.expanduser(args.out))
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(stats, fh, ensure_ascii=False, indent=1)
    t = stats["totals"]
    print("wrote %s\n  period   %s (%d days)\n  sessions %d   prompts %d   tokens %s   projects %d"
          % (out, stats["meta"]["period"]["label"], stats["meta"]["period"]["days"],
             t["sessions_human"], t["prompts"], format(t["tokens"], ","), t["projects"]), file=sys.stderr)
    if not stats["meta"]["coverage"]["complete"]:
        print("  warning: transcripts are missing for %d day(s) that have prompts in history.jsonl"
              % len(stats["meta"]["coverage"]["missing_days"]), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
