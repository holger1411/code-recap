"""Build a made-up Claude Code data directory.

Used by the tests and to produce the demo in examples/. Nothing here comes from
a real machine: project names, prompts and numbers are invented.

    python3 tests/fake_data.py /tmp/fake-claude        # 30 days of invented usage
"""
from __future__ import annotations

import json
import os
import random
import sys
import uuid
from datetime import datetime, timedelta, timezone


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + \
        "%03dZ" % int((ts % 1) * 1000)


def slug(cwd):
    return cwd.replace("/", "-").replace(".", "-")


class Session:
    """Writes one transcript file the way Claude Code lays it out."""

    def __init__(self, root, cwd, sid=None, parent=None, agent=None, entry="cli"):
        self.sid = sid or str(uuid.uuid4())
        self.cwd = cwd
        self.entry = entry
        self.sub = parent is not None
        base = os.path.join(root, "projects", slug(parent.cwd if parent else cwd))
        if parent is None:
            self.path = os.path.join(base, self.sid + ".jsonl")
        else:
            folder = os.path.join(base, parent.sid, "subagents")
            self.path = os.path.join(folder, "agent-%s.jsonl" % self.sid[:12])
            os.makedirs(folder, exist_ok=True)
            with open(self.path[:-6] + ".meta.json", "w", encoding="utf-8") as fh:
                json.dump({"agentType": agent or "general-purpose", "isBuiltIn": True, "model": "sonnet"}, fh)
            self.sid = parent.sid
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.lines = []
        self.n = 0

    def _base(self, ts):
        self.n += 1
        return {"uuid": "%s-%06d" % (os.path.basename(self.path)[:14], self.n), "sessionId": self.sid,
                "cwd": self.cwd, "timestamp": iso(ts), "entrypoint": self.entry, "isSidechain": self.sub}

    def prompt(self, ts, text, source="typed"):
        d = self._base(ts)
        d.update({"type": "user", "promptSource": source, "permissionMode": "default",
                  "message": {"role": "user", "content": text}})
        self.lines.append(d)

    def mid_turn_prompt(self, ts, text):
        d = self._base(ts)
        d.update({"type": "attachment", "attachment": {
            "type": "queued_command", "prompt": text, "commandMode": "prompt",
            "origin": {"kind": "human"}, "source_uuid": "q-" + d["uuid"], "timestamp": iso(ts)}})
        self.lines.append(d)

    def peer_message(self, ts, text):
        """A message from another Claude session: must never count as a prompt."""
        d = self._base(ts)
        d.update({"type": "user", "message": {"role": "user",
                  "content": "Another Claude session sent a message: " + text}})
        self.lines.append(d)

    def system_text(self, ts, text):
        d = self._base(ts)
        d.update({"type": "user", "isMeta": True, "message": {"role": "user", "content": text}})
        self.lines.append(d)

    def assistant(self, ts, model, usage, blocks):
        """One API response. Written as one line per content block, each line
        repeating the same message id and usage, as Claude Code does."""
        mid = "msg_" + uuid.uuid4().hex[:20]
        for i, block in enumerate(blocks):
            d = self._base(ts + i * 0.2)
            d.update({"type": "assistant", "effort": "high", "requestId": "req_" + mid[4:],
                      "message": {"id": mid, "role": "assistant", "model": model,
                                  "usage": dict(usage), "content": [block]}})
            self.lines.append(d)

    def tool_result(self, ts, error=False):
        d = self._base(ts)
        d.update({"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_x%d" % self.n, "content": "ok", "is_error": error}]}})
        self.lines.append(d)

    def system(self, ts, subtype, **extra):
        d = self._base(ts)
        d.update({"type": "system", "subtype": subtype})
        d.update(extra)
        self.lines.append(d)

    def attachment(self, ts, payload):
        d = self._base(ts)
        d.update({"type": "attachment", "attachment": payload})
        self.lines.append(d)

    def title(self, text):
        self.lines.append({"type": "ai-title", "aiTitle": text, "sessionId": self.sid})

    def mirror_line(self):
        """A request mirror: large, and skipped by the collector without parsing."""
        self.lines.append({"type": "api-request-blob", "sessionId": self.sid, "message": {"content": "x" * 50}})

    def save(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            for d in self.lines:
                fh.write(json.dumps(d, separators=(",", ":")) + "\n")
        last = max((l.get("timestamp") for l in self.lines if l.get("timestamp")), default=None)
        if last:
            stamp = datetime.strptime(last[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
            os.utime(self.path, (stamp, stamp))


def text(t):
    return {"type": "text", "text": t}


def tool(name, **inp):
    return {"type": "tool_use", "id": "toolu_" + uuid.uuid4().hex[:16], "name": name, "input": inp}


def usage(inp=0, out=0, read=0, write=0):
    return {"input_tokens": inp, "output_tokens": out, "cache_read_input_tokens": read,
            "cache_creation_input_tokens": write}


def write_history(root, entries):
    """entries: (ts, text, cwd, session id)"""
    with open(os.path.join(root, "history.jsonl"), "w", encoding="utf-8") as fh:
        for ts, display, cwd, sid in sorted(entries):
            fh.write(json.dumps({"display": display, "pastedContents": {}, "timestamp": int(ts * 1000),
                                 "project": cwd, "sessionId": sid}) + "\n")


# --------------------------------------------------------------------------
# A small, exact scenario for the tests
# --------------------------------------------------------------------------


def make_small(root, day):
    """Two sessions and one subagent on `day` (a datetime at midnight, local time).

    Returns the numbers a correct collector must report.
    """
    t = day.replace(hour=10).timestamp()
    cwd = "/home/demo/work/atlas"
    history = []

    a = Session(root, cwd)
    a.title("Fix the importer")
    a.mirror_line()
    a.attachment(t, {"type": "mcp_instructions_delta", "addedNames": ["claude.ai Gmail", "weather"]})
    a.attachment(t, {"type": "deferred_tools_delta",
                     "addedNames": ["mcp__claude_ai_Gmail__send", "mcp__weather__get", "mcp__notes__add", "Read"]})
    # The session began long before the recap period: none of this may be counted.
    long_ago = t - 60 * 86400
    a.prompt(long_ago, "an old prompt from two months back")
    a.tool_result(long_ago + 5, error=True)
    a.prompt(long_ago + 6, "[Request interrupted by user]", source="system")
    a.prompt(t + 1, "please fix the importer")
    history.append((t + 1, "please fix the importer", cwd, a.sid))
    a.assistant(t + 5, "claude-opus-5-5", usage(10, 100, 1000, 200),
                [{"type": "thinking", "thinking": ""}, text("You're absolutely right, on it."),
                 tool("Bash", command="git status"), tool("Skill", skill="tdd")])
    a.tool_result(t + 8)
    a.tool_result(t + 9, error=True)
    a.mid_turn_prompt(t + 20, "also update the docs, thanks")
    history.append((t + 20, "also update the docs, thanks", cwd, a.sid))
    a.assistant(t + 30, "claude-opus-5-5", usage(5, 50, 2000, 0),
                [tool("mcp__weather__get", city="x"), tool("Write", file_path="/x/a.py", content="a\nb\nc\n"),
                 tool("Agent", subagent_type="Explore", model="sonnet", prompt="look around")])
    a.peer_message(t + 40, "<teammate-message>done</teammate-message>")
    a.system_text(t + 41, "Base directory for this skill: /x")
    a.system(t + 60, "turn_duration", durationMs=59000, messageCount=4)
    a.system(t + 61, "compact_boundary", compactMetadata={"trigger": "auto", "preTokens": 150000})
    a.prompt(t + 100, "continue")
    history.append((t + 100, "continue", cwd, a.sid))
    a.prompt(t + 101, "[Request interrupted by user]", source="system")
    a.assistant(t + 110, "claude-sonnet-5-5", usage(1, 10, 100, 0), [text("Done.")])
    a.save()

    sub = Session(root, cwd, parent=a, agent="Explore")
    sub.prompt(t + 31, "look around", source="system")
    sub.assistant(t + 33, "claude-sonnet-5-5", usage(2, 20, 300, 30), [tool("Read", file_path="/x/a.py")])
    sub.assistant(t + 36, "claude-sonnet-5-5", usage(2, 30, 400, 0), [text("Found it.")])
    sub.save()

    b = Session(root, "/home/demo/work/lumen")
    tb = day.replace(hour=23, minute=30).timestamp()
    b.prompt(tb, "continue")
    history.append((tb, "continue", b.cwd, b.sid))
    b.assistant(tb + 4, "claude-opus-5-5", usage(3, 40, 500, 0), [text("Sure.")])
    b.save()

    headless = Session(root, "/tmp/scratchpad/run-1", entry="sdk-cli")
    headless.prompt(t + 200, "Answer with ok.", source="sdk")
    headless.assistant(t + 202, "claude-haiku-5-5", usage(1, 2, 0, 0), [text("ok")])
    headless.save()

    write_history(root, history)
    return {
        "prompts": 4,                      # 3 typed + 1 mid-turn; peer and system text do not count
        "sessions_human": 2,
        "sessions_headless": 1,
        "tokens_input": 10 + 5 + 1 + 2 + 2 + 3 + 1,
        "tokens_output": 100 + 50 + 10 + 20 + 30 + 40 + 2,
        "tokens_cache_read": 1000 + 2000 + 100 + 300 + 400 + 500,
        "tokens_cache_write": 200 + 30,
        "tool_calls": 6,                   # Bash, Skill, mcp, Write, Agent, Read
        "subagent_tokens": (2 + 20 + 300 + 30) + (2 + 30 + 400),
        "projects": 2,                     # the scratch folder is not a project
    }


# --------------------------------------------------------------------------
# A month of invented usage for the demo
# --------------------------------------------------------------------------

PROJECTS = ["paper-boat", "lumen-api", "atlas", "tidepool", "night-market", "kite"]
PROMPTS = ["continue", "looks good, ship it", "can you add tests for the edge cases?", "why is the build red",
           "please make the header sticky", "try again without the cache", "ok", "nice, thanks",
           "refactor this into smaller functions and keep the public interface the same",
           "what would you do differently here?", "run the tests", "continue", "that is not what I meant",
           "write a short changelog entry for this", "please check the mobile layout too"]
SKILLS = ["tdd", "code-review", "frontend-design", "release-notes", "docs"]
MCP = [("github", "create_pull_request"), ("linear", "get_issue"), ("playwright", "navigate"),
       ("github", "list_issues"), ("sentry", "get_event")]
CONNECTED = ["github", "linear", "playwright", "sentry", "figma", "notion", "slack", "postgres",
             "claude.ai Gmail", "claude.ai Google Drive", "stripe", "vercel"]
MODELS = ["claude-opus-5-5"] * 6 + ["claude-sonnet-5-5"] * 3 + ["claude-haiku-5-5"]
BASH = ["git status", "npm test", "npm run build", "git diff", "rg TODO", "pytest -q", "ls src", "git log -3"]


def make_month(root, days=30, seed=7, now=None):
    rnd = random.Random(seed)
    now = now or datetime.now()
    history = []
    for back in range(days - 1, -1, -1):
        day = (now - timedelta(days=back)).replace(hour=0, minute=0, second=0, microsecond=0)
        if rnd.random() < 0.17 and back != 0:
            continue                                   # a day off
        for _ in range(rnd.choice([1, 1, 2, 2, 3])):
            project = rnd.choice(PROJECTS[:4] if rnd.random() < 0.8 else PROJECTS)
            cwd = "/home/demo/code/" + project
            s = Session(root, cwd)
            s.title("Work on " + project)
            # A night owl: most sessions start in the afternoon or late evening.
            start = day.timestamp() + rnd.choice([13, 14, 16, 20, 21, 22, 22, 23]) * 3600 + rnd.random() * 3000
            if back == 0:
                start = min(start, now.timestamp() - 4000)
            ts = start
            s.attachment(ts, {"type": "mcp_instructions_delta", "addedNames": CONNECTED})
            for p in range(rnd.randint(3, 18)):
                words = rnd.choice(PROMPTS)
                if rnd.random() < 0.25 and p:
                    s.mid_turn_prompt(ts, words)
                else:
                    s.prompt(ts, words)
                history.append((ts, words, cwd, s.sid))
                turn_start = ts
                for _ in range(rnd.randint(2, 22)):
                    ts += rnd.uniform(4, 40)
                    blocks = [text("Working on it.")] if rnd.random() < 0.3 else []
                    roll = rnd.random()
                    if roll < 0.45:
                        blocks.append(tool("Bash", command=rnd.choice(BASH)))
                    elif roll < 0.70:
                        blocks.append(tool("Read", file_path="/home/demo/code/%s/src/app.ts" % project))
                    elif roll < 0.85:
                        blocks.append(tool("Edit", file_path="src/app.%s" % rnd.choice(["ts", "ts", "py", "md", "css"]),
                                           old_string="a", new_string="a\nb\nc"))
                    elif roll < 0.90:
                        server, name = rnd.choice(MCP)
                        blocks.append(tool("mcp__%s__%s" % (server, name)))
                    elif roll < 0.93:
                        blocks.append(tool("Skill", skill=rnd.choice(SKILLS)))
                    elif roll < 0.96:
                        blocks.append(tool("Agent", subagent_type=rnd.choice(["Explore", "general-purpose"]),
                                           model="sonnet", prompt="go"))
                        sub = Session(root, cwd, parent=s, agent="Explore")
                        sub_ts = ts
                        for _ in range(rnd.randint(4, 30)):
                            sub_ts += rnd.uniform(3, 25)
                            sub.assistant(sub_ts, "claude-sonnet-5-5",
                                          usage(3, rnd.randint(80, 900), rnd.randint(20000, 160000), rnd.randint(0, 9000)),
                                          [tool("Read", file_path="x")])
                        sub.save()
                    blocks = blocks or [text("Done.")]
                    s.assistant(ts, rnd.choice(MODELS),
                                usage(rnd.randint(2, 40), rnd.randint(120, 2600), rnd.randint(30000, 320000),
                                      rnd.randint(0, 22000)), blocks)
                    if rnd.random() < 0.03:
                        s.tool_result(ts + 1, error=True)
                s.system(ts, "turn_duration", durationMs=int((ts - turn_start) * 1000), messageCount=5)
                if rnd.random() < 0.04:
                    s.system(ts, "compact_boundary", compactMetadata={"trigger": "auto", "preTokens": 180000})
                if rnd.random() < 0.015:
                    s.system_text(ts, "[Usage limit reached; a short grace allowance remains]")
                ts += rnd.uniform(20, 500)
            s.save()
    write_history(root, history)


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "fake-claude"
    make_month(target)
    print("wrote", target)
