#!/usr/bin/env python3
"""Turn stats.json (from collect.py) into a self-contained recap.html.

    python3 build.py --stats stats.json --out recap.html
    python3 build.py --stats stats.json --copy copy.json --public --out recap-public.html

The private cut shows project names, session titles and prompt quotes. The
public cut (--public) is made for sharing: every name and quote is removed
from the page, including from its source code.

Text comes from copy.json. Numbers are never typed into the copy: they are
written as placeholders such as {{tokens.total|compact}} and filled in here
from stats.json, so a recap cannot show a number that was not measured.
Standard library only.
"""
from __future__ import annotations

import argparse
import base64
import html
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ASSETS = os.path.join(os.path.dirname(HERE), "assets")

SCENE_ORDER = ["intro", "tokens", "calendar", "clock", "time", "projects", "git", "models",
               "tools", "kit", "agents", "words", "friction", "archetype", "summary"]
COPY_FIELDS = ("kicker", "headline", "body")

# Parts of stats.json that name things. Placeholders pointing here are refused
# in the public cut.
PRIVATE_PATHS = (
    "projects.list", "projects.top", "sessions.longest.title", "sessions.longest.project",
    "sessions.biggest.title", "sessions.biggest.project", "sessions.longest_run.title",
    "sessions.longest_run.project", "prompts.top_words", "prompts.top_repeated",
    "prompts.longest_excerpt", "prompts.shortest_text", "skills.top", "mcp.top", "mcp.top_tools",
    "mcp.servers_unused", "subagents.types", "activity.latest_night.project",
    "activity.earliest_morning.project", "habits.slash_commands",
    "tools.top", "tools.bash_top",
)

# Hour-by-hour data shows when somebody works and when they do not. The public cut
# leaves it out; the clock card then shows only the earliest and the latest prompt.
SCHEDULE_PATHS = (
    "activity.by_hour", "activity.claude_by_hour", "activity.matrix", "activity.peak_hour",
    "activity.day_starts_at_hour", "claude.quiet_hours", "claude.messages_in_your_quiet_hours",
)

# Model names the collector recognised. Any other id (a private deployment, a gateway
# alias, an ARN) could name an employer or an account, so the public cut hides it.
RE_KNOWN_MODEL = re.compile(r"^(Fable|Mythos|Opus|Sonnet|Haiku)( \d+(\.\d+)?)?$", re.I)
# Every place in stats.json that holds a model name.
MODEL_PATHS = ("models.", "subagents.models.")


def public_model_rows(models):
    rows, other = [], 0.0
    for m in models:
        if RE_KNOWN_MODEL.match(str(m.get("label", ""))):
            rows.append({"name": m["label"], "v": m["share"]})
        else:
            other += m.get("share") or 0
    rows = rows[:5]
    if other > 0:
        rows = rows[:4] + [{"name": "Other models", "v": round(other, 4)}]
    return rows


# Shell commands that say nothing about the user's own projects. In the public
# cut, any other command name (a private script, an internal CLI) is left out.
COMMON_SHELL = frozenset("""
awk brew bun bundle cargo cat cd chmod claude cmake composer cp curl deno diff docker dotnet du echo env
ffmpeg ffprobe find gcc gh git go gradle grep head java jq kill kubectl ln ls lsof make mkdir mv mvn node
npm npx open php pip pip3 pnpm ps psql pytest python python3 rg rm rsync ruby rustc sed sleep sort sqlite3
swift tail tar terraform test touch tsc tsx unzip uv vercel wc wget which xargs xcodebuild yarn zip
""".split())

# --------------------------------------------------------------------------
# Formatting
# --------------------------------------------------------------------------


def fmt_int(n):
    return format(int(round(n)), ",")


def fmt_compact(n):
    n = float(n)
    a = abs(n)
    for limit, suffix in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e4, "K")):
        if a >= limit:
            unit = 1e3 if suffix == "K" else limit
            value = n / unit
            return ("%.0f" if abs(value) >= 100 else "%.1f") % value + suffix
    return fmt_int(n)


def fmt_pct(n):
    n = float(n) * 100
    if 0 < n < 1:
        return "<1%"
    return "%d%%" % round(n)


def fmt_duration(minutes):
    minutes = int(round(float(minutes)))
    if minutes < 60:
        return "%d min" % minutes
    return "%dh %02dm" % divmod(minutes, 60)


def fmt_hour(h):
    return "%02d:00" % int(h)


FORMATTERS = {
    "int": fmt_int,
    "compact": fmt_compact,
    "pct": fmt_pct,
    "duration": fmt_duration,
    "hour": fmt_hour,
    "x": lambda n: ("%.1f" % float(n)).rstrip("0").rstrip(".") + "×",
    "round": lambda n: fmt_int(round(float(n))),
    "raw": str,
}

RE_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z0-9_.]+)\s*(?:\|\s*([a-z]+)\s*)?\}\}")


class CopyError(Exception):
    pass


def lookup(stats, path):
    node = stats
    for part in path.split("."):
        if isinstance(node, list):
            try:
                node = node[int(part)]
            except (ValueError, IndexError):
                raise CopyError("no value at '%s'" % path)
        elif isinstance(node, dict) and part in node:
            node = node[part]
        else:
            raise CopyError("no value at '%s'" % path)
    if node is None or isinstance(node, (dict, list)):
        raise CopyError("'%s' is not a single value" % path)
    return node


def is_private(path):
    if path.endswith((".title", ".project")):
        return True
    return any(path == p or path.startswith(p + ".") for p in PRIVATE_PATHS)


# "one" is left out on purpose: it is far more often a pronoun than a count.
RE_NUMBER_WORD = re.compile(
    r"\b(two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|twenty|thirty|forty|fifty|"
    r"sixty|seventy|eighty|ninety|hundred|thousand|million|billion|trillion)s?\b", re.I)


def render_text(template, stats, public, where):
    """Fill placeholders, escape HTML, apply *emphasis* and **highlight**."""
    if not isinstance(template, str):
        raise CopyError("%s must be text" % where)
    leftover = RE_PLACEHOLDER.sub("", template)
    if re.search(r"\d", leftover):
        raise CopyError(
            "%s contains a number typed by hand: %r. Write every number as a placeholder, "
            "for example {{tokens.total|compact}}." % (where, template))
    word = RE_NUMBER_WORD.search(leftover)
    if word:
        raise CopyError(
            "%s spells out a number (%r): %r. A number written as a word is still typed by "
            "hand; use a placeholder, or rephrase." % (where, word.group(0), template))

    if "{{" in leftover or "}}" in leftover:
        raise CopyError(
            "%s has a placeholder that could not be read: %r. Write it as {{path.to.value}} or "
            "{{path.to.value|format}}, with a lower-case format name." % (where, template))

    def fill(match):
        path, name = match.group(1), match.group(2)
        if public and is_private(path):
            raise CopyError("%s uses {{%s}}, which names something private and cannot appear "
                            "in the public cut. Add a '<field>_public' variant." % (where, path))
        if public and any(path == p or path.startswith(p + ".") for p in SCHEDULE_PATHS):
            raise CopyError("%s uses {{%s}}, which shows your daily schedule and is left out of the "
                            "public cut. Add a '<field>_public' variant." % (where, path))
        value = lookup(stats, path)
        if (public and path.startswith(MODEL_PATHS) and isinstance(value, str)
                and not RE_KNOWN_MODEL.match(value)):
            value = "another model"
        if name:
            if name not in FORMATTERS:
                raise CopyError("%s: unknown format '%s' (use one of: %s)"
                                % (where, name, ", ".join(sorted(FORMATTERS))))
            try:
                return FORMATTERS[name](value)
            except (TypeError, ValueError):
                raise CopyError("%s: '%s' cannot be formatted as %s" % (where, path, name))
        if isinstance(value, bool):
            return str(value)
        if isinstance(value, (int, float)):
            return fmt_int(value) if float(value).is_integer() else str(value)
        return str(value)

    text = RE_PLACEHOLDER.sub(fill, template)
    text = html.escape(text, quote=False)
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"\*(.+?)\*", r"<em>\1</em>", text)
    return text


# --------------------------------------------------------------------------
# Default copy: used when copy.json leaves a field out
# --------------------------------------------------------------------------


def default_copy(s, hide_schedule=False):
    a, t = s["activity"], s["totals"]
    clock_public = {}
    early, night = a.get("early_share", 0), a.get("night_share", 0)
    if early >= 0.2:
        clock_head = "The early shift is *yours*."
        clock_body = "{{activity.early_share|pct}} of your prompts were sent before most people have had coffee."
    elif night >= 0.2:
        clock_head = "You do your best work *after dark*."
        clock_body = "{{activity.night_share|pct}} of your prompts were sent late at night."
    else:
        clock_head = "Your busiest hour starts at *{{activity.peak_hour|hour}}*."
        clock_body = "That is when most of your prompts went out."
        clock_public = {"headline_public": "From the first prompt to the *last*.",
                        "body_public": "The earliest and the latest moment you reached for Claude."}
    if s["claude"].get("unattended_share", 0) >= 0.25:
        more = " And {{claude.unattended_share|pct}} of Claude's work happened after you had walked away."
        clock_body += more
        if clock_public:
            clock_public["body_public"] += more
    if hide_schedule and clock_public:
        clock_head, clock_body = clock_public["headline_public"], clock_public["body_public"]
    return {
        "intro": {
            "kicker": "Claude Code Recap",
            "headline": "Your last {{meta.period.days}} days with *Claude*.",
            "body": "{{meta.period.label}}",
        },
        "tokens": {
            "kicker": "Tokens",
            "headline": "Together you moved a *lot* of text.",
            "body": "Claude wrote {{tokens.output|compact}} tokens for you. "
                    "That is about {{tokens.novels_written|int}} novels.",
        },
        "calendar": {
            "kicker": "Your rhythm",
            "headline": "You showed up on *{{totals.active_days}}* of {{meta.period.days}} days.",
            "body": "Your longest streak ran {{totals.longest_streak_days}} days in a row.",
        },
        "clock": dict({"kicker": "Your clock", "headline": clock_head, "body": clock_body}, **clock_public),
        "time": {
            "kicker": "Time",
            "headline": "Claude put in *{{totals.active_hours|round}} hours* for you.",
            "body": "The longest single stretch on one prompt: {{sessions.longest_run_minutes|duration}}.",
        },
        "projects": {
            "kicker": "Projects",
            "headline": "You worked on *{{totals.projects}}* projects.",
            "body": "Your favourite was {{projects.top}}, with {{projects.top_share|pct}} of your prompts.",
            "body_public": "Your favourite took {{projects.top_share|pct}} of your prompts.",
        },
        "git": {
            "kicker": "Shipped",
            "headline": "*{{git.commits|int}}* commits landed.",
            "body": "{{git.claude_share|pct}} of them were co-authored by Claude.",
        },
        "models": {
            "kicker": "Models",
            "headline": "Your go-to model was *{{models.top}}*.",
            "body": "You used {{models.count}} different models.",
        },
        "tools": {
            "kicker": "Toolbelt",
            "headline": "Claude reached for a tool *{{tools.total|compact}}* times.",
            "body": "That is {{tools.per_prompt|round}} tool calls for every prompt you sent.",
        },
        "kit": {
            "kicker": "Skills & MCP",
            "headline": "Your setup, *in use*.",
            "body": "A typical session used {{skills.avg_per_session}} skills and "
                    "{{mcp.avg_per_session}} MCP servers.",
        },
        "agents": {
            "kicker": "Subagents",
            "headline": "You sent out *{{subagents.spawned|int}}* subagents.",
            "body": "At the peak, {{subagents.peak_parallel}} Claudes were working for you at once.",
        },
        "words": {
            "kicker": "Your words",
            "headline": "You wrote *{{prompts.count|int}}* prompts.",
            "body": "Half of them were shorter than {{prompts.words_median}} words.",
        },
        "friction": {
            "kicker": "The fine print",
            "headline": "It was not *all* smooth.",
            "body": "Every month has a few of these.",
        },
        "archetype": {
            "kicker": "Your Claude Code type",
            "headline": "*{{archetype.name}}*",
            "body": "With a streak of {{archetype.runner_up}}.",
        },
        "summary": {
            "kicker": "{{meta.period.label}}",
            "headline": "My {{meta.period.days}} days with Claude Code",
            "body": "",
        },
    }


# --------------------------------------------------------------------------
# View model: the only data that is written into the page
# --------------------------------------------------------------------------


def available_scenes(s):
    t = s["totals"]
    checks = {
        "intro": True,
        "tokens": s["tokens"]["total"] > 0,
        "calendar": t["active_days"] > 0,
        "clock": t["prompts"] >= 10,
        "time": t["active_hours"] > 0,
        "projects": s["projects"]["count"] >= 1,
        "git": s["git"]["available"] and s["git"]["commits"] > 0,
        "models": s["models"]["count"] >= 1,
        "tools": s["tools"]["total"] > 0,
        "kit": s["skills"]["invocations"] + s["mcp"]["calls"] > 0,
        "agents": s["subagents"]["spawned"] >= 3,
        "words": t["prompts"] >= 10,
        "friction": sum(s["friction"].values()) + s["sessions"]["compactions"] > 0,
        "archetype": t["prompts"] >= 10,
        "summary": True,
    }
    return [name for name in SCENE_ORDER if checks[name]]


ARCHETYPE_FACTS = {
    "orchestrator": [("subagents.spawned", "compact", "subagents sent out"),
                     ("subagents.token_share", "pct", "of tokens spent by subagents"),
                     ("subagents.peak_parallel", "int", "working at once")],
    "night_owl": [("activity.night_share", "pct", "of prompts late at night"),
                  ("totals.active_days", "int", "active days"),
                  ("totals.prompts", "compact", "prompts")],
    "early_bird": [("activity.early_share", "pct", "of prompts in the early hours"),
                   ("totals.active_days", "int", "active days"),
                   ("totals.prompts", "compact", "prompts")],
    "marathoner": [("sessions.longest_run_minutes", "duration", "longest run on one prompt"),
                   ("totals.active_hours", "round", "hours of work"),
                   ("totals.longest_streak_days", "int", "day streak")],
    "juggler": [("totals.projects", "int", "projects"),
                ("totals.sessions_human", "int", "sessions"),
                ("totals.active_days", "int", "active days")],
    "toolsmith": [("mcp.servers_used", "int", "MCP servers in use"),
                  ("skills.distinct", "int", "different skills"),
                  ("tools.total", "compact", "tool calls")],
    "delegator": [("tools.per_prompt", "round", "tool calls per prompt"),
                  ("claude.unattended_share", "pct", "of the work done unattended"),
                  ("tools.total", "compact", "tool calls")],
    "conversationalist": [("sessions.avg_prompts", "round", "prompts per session"),
                          ("totals.prompts", "compact", "prompts"),
                          ("prompts.words_total", "compact", "words written")],
    "shipper": [("git.commits", "compact", "commits"),
                ("git.claude_share", "pct", "co-authored by Claude"),
                ("git.lines_added", "compact", "lines added")],
}


def build_view(s, public, hide_schedule=False):
    a, t, tok = s["activity"], s["totals"], s["tokens"]
    longest_run = s["sessions"].get("longest_run") or {}
    projects = [p for p in s["projects"]["list"] if p["prompts"] > 0][:5]
    top_repeated = (s["prompts"].get("top_repeated") or [None])[0]
    hidden = public

    def named(rows, key="name", value="count", limit=5):
        return [{"name": r[key], "v": r[value]} for r in rows[:limit]]

    facts = []
    for path, fmt, label in ARCHETYPE_FACTS.get(s["archetype"]["id"], []):
        try:
            facts.append({"value": FORMATTERS[fmt](lookup(s, path)), "label": label})
        except CopyError:
            pass

    data = {
        "tokens": {
            "total": tok["total"], "output": tok["output"], "fresh": tok["fresh"],
            "cache_share": tok["cache_read_share"], "novels": tok["novels_written"],
            "wikipedias": tok["wikipedias"],
        },
        "calendar": {
            "days": [{"n": int(d["date"][-2:]), "wd": d["weekday"], "v": d["tokens"], "p": d["prompts"],
                      "label": d["label"]} for d in a["days"]],
            "active": t["active_days"], "total": s["meta"]["period"]["days"],
            "streak": t["longest_streak_days"],
            "busiest": a["busiest_day"] and {"label": a["busiest_day"]["label"],
                                             "tokens": a["busiest_day"]["tokens"]},
        },
        # Without the schedule, the card (and the page source) holds two times and nothing else.
        "clock": {
            "simple": True,
            "first": (a.get("first_prompt") or a.get("earliest_morning") or {}).get("time"),
            "last": (a.get("last_prompt") or a.get("latest_night") or {}).get("time"),
        } if (public or hide_schedule) else {
            "you": a["by_hour"], "claude": a["claude_by_hour"], "peak": a["peak_hour"],
            "first": a["earliest_morning"] and a["earliest_morning"]["time"],
            "last": a["latest_night"] and a["latest_night"]["time"],
            "unattended": s["claude"]["unattended_share"],
            "quiet_messages": s["claude"]["messages_in_your_quiet_hours"],
            "weekend": a["weekend_share"],
        },
        "time": {
            "hours": t["active_hours"], "agent_hours": t["agent_hours"],
            "sessions": t["sessions_human"], "prompts": t["prompts"],
            "run_minutes": s["sessions"]["longest_run_minutes"],
            "run_date": longest_run.get("date"),
            "run_project": None if hidden else longest_run.get("project"),
        },
        "projects": {
            "count": s["projects"]["count"],
            "rows": [{"name": ("Project %d" % (i + 1)) if hidden else p["name"], "v": p["prompts"]}
                     for i, p in enumerate(projects)],
            "born": s["git"]["projects_born"],
        },
        "git": {
            "commits": s["git"]["commits"], "claude_share": s["git"]["claude_share"],
            "added": s["git"]["lines_added"], "removed": s["git"]["lines_removed"],
            "repos": s["git"]["repos"],
        },
        "models": {"rows": public_model_rows(s["models"]["list"]) if hidden else
                   [{"name": m["label"], "v": m["share"]} for m in s["models"]["list"][:5]]},
        "tools": {
            "total": s["tools"]["total"],
            # Built-in tool names are the same for everyone; MCP tool names carry server names.
            "rows": named([t for t in s["tools"]["top"]
                           if not (hidden and str(t.get("name", "")).startswith("mcp__"))]),
            "shell": named([t for t in s["tools"]["bash_top"]
                            if not hidden or t.get("name") in COMMON_SHELL], limit=3),
            "lines": s["tools"]["lines_written"],
        },
        "kit": {
            "skills": {"distinct": s["skills"]["distinct"], "uses": s["skills"]["invocations"],
                       "avg": s["skills"]["avg_per_session"],
                       "top": [] if hidden else [r["name"] for r in s["skills"]["top"][:3]]},
            "mcp": {"connected": s["mcp"]["servers_connected"], "used": s["mcp"]["servers_used"],
                    "calls": s["mcp"]["calls"], "avg": s["mcp"]["avg_per_session"],
                    "top": [] if hidden else [r["name"] for r in s["mcp"]["top"][:3]]},
        },
        "agents": {
            "spawned": s["subagents"]["spawned"], "share": s["subagents"]["token_share"],
            "peak": s["subagents"]["peak_parallel"],
            "peak_when": s["subagents"]["peak_parallel_when"],
            "leverage": s["subagents"]["leverage"],
        },
        "words": {
            "prompts": s["prompts"]["count"], "median": s["prompts"]["words_median"],
            "please": s["prompts"]["please"], "thanks": s["prompts"]["thanks"],
            "mid_turn": s["habits"]["mid_turn_share"], "images": s["habits"]["images_pasted"],
            "quote": None if hidden or not top_repeated else top_repeated,
        },
        "friction": {
            "limits": s["friction"]["usage_limit_hits"], "compactions": s["sessions"]["compactions"],
            "interrupts": s["friction"]["interrupts"], "right": s["claude"]["absolutely_right"],
            "errors": s["friction"]["tool_errors"], "sorry": s["claude"]["sorry"],
        },
        "archetype": {"id": s["archetype"]["id"], "name": s["archetype"]["name"],
                      "runner_up": s["archetype"]["runner_up"], "facts": facts},
        "summary": {
            "tiles": [
                {"v": tok["total"], "f": "compact", "label": "tokens"},
                {"v": t["prompts"], "f": "compact", "label": "prompts"},
                {"v": t["active_hours"], "f": "int", "label": "hours of work"},
                {"v": t["projects"], "f": "int", "label": "projects"},
                {"v": s["git"]["commits"], "f": "compact", "label": "commits"}
                if s["git"]["available"] else
                {"v": s["tools"]["total"], "f": "compact", "label": "tool calls"},
                {"v": s["subagents"]["spawned"], "f": "compact", "label": "subagents"}
                if s["subagents"]["spawned"] >= 3 else
                {"v": t["sessions_human"], "f": "int", "label": "sessions"},
            ],
            "archetype": s["archetype"]["name"],
            "spark": [d["tokens"] for d in a["days"]],
            "first": a["days"][0]["label"] if a["days"] else "",
            "last": a["days"][-1]["label"] if a["days"] else "",
        },
    }
    return data


def build_copy(stats, custom, scenes, public, hide_schedule=False):
    """Resolve copy for every scene: custom text first, defaults as fallback."""
    defaults = default_copy(stats, hide_schedule)
    out, problems = {}, []
    for scene in scenes:
        mine = custom.get(scene) or {}
        if not isinstance(mine, dict):
            problems.append("copy for '%s' must be an object" % scene)
            mine = {}
        out[scene] = {}
        for field in COPY_FIELDS:
            candidates = []
            if public and mine.get(field + "_public") is not None:
                candidates.append((mine[field + "_public"], "copy.%s.%s_public" % (scene, field), True))
            if mine.get(field) is not None:
                candidates.append((mine[field], "copy.%s.%s" % (scene, field), True))
            if public and defaults[scene].get(field + "_public") is not None:
                candidates.append((defaults[scene][field + "_public"], "default", False))
            candidates.append((defaults[scene].get(field, ""), "default", False))
            for template, where, is_custom in candidates:
                try:
                    out[scene][field] = render_text(template, stats, public, where)
                    break
                except CopyError as err:
                    if is_custom:
                        problems.append(str(err))
            else:
                out[scene][field] = ""
    unknown = sorted(set(custom) - set(SCENE_ORDER))
    if unknown:
        problems.append("copy.json has unknown scenes: %s (known: %s)"
                        % (", ".join(unknown), ", ".join(SCENE_ORDER)))
    return out, problems


def font_css():
    """@font-face rules with the bundled fonts inlined, or '' if they are missing."""
    rules = []
    for filename, style in (("newsreader-latin-opsz-normal.woff2", "normal"),
                            ("newsreader-latin-opsz-italic.woff2", "italic")):
        path = os.path.join(ASSETS, "fonts", filename)
        try:
            with open(path, "rb") as fh:
                data = base64.b64encode(fh.read()).decode("ascii")
        except OSError:
            continue
        rules.append("@font-face{font-family:'Newsreader';font-style:%s;font-weight:200 800;"
                     "font-display:block;src:url(data:font/woff2;base64,%s) format('woff2');}"
                     % (style, data))
    return "\n".join(rules)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Build recap.html from stats.json.")
    ap.add_argument("--stats", required=True, help="stats.json written by collect.py")
    ap.add_argument("--copy", help="copy.json with your own texts (optional)")
    ap.add_argument("--out", default="recap.html")
    ap.add_argument("--public", action="store_true",
                    help="shareable cut: no project names, session titles or prompt quotes")
    ap.add_argument("--hide-schedule", action="store_true",
                    help="leave the hour-by-hour chart out of this cut as well; the clock card then shows "
                         "only the earliest and the latest prompt (the public cut always does this)")
    ap.add_argument("--template", default=os.path.join(ASSETS, "template.html"))
    args = ap.parse_args(argv)

    try:
        with open(os.path.expanduser(args.stats), "r", encoding="utf-8") as fh:
            stats = json.load(fh)
    except (OSError, ValueError) as err:
        print("error: cannot read stats file: %s" % err, file=sys.stderr)
        return 2
    if stats.get("meta", {}).get("schema") != 1:
        print("error: %s was not written by a compatible collect.py" % args.stats, file=sys.stderr)
        return 2
    custom = {}
    if args.copy:
        try:
            with open(os.path.expanduser(args.copy), "r", encoding="utf-8") as fh:
                custom = json.load(fh)
        except (OSError, ValueError) as err:
            print("error: cannot read copy file: %s" % err, file=sys.stderr)
            return 2
        if not isinstance(custom, dict):
            print("error: copy.json must be an object keyed by scene name", file=sys.stderr)
            return 2
    try:
        with open(args.template, "r", encoding="utf-8") as fh:
            template = fh.read()
    except OSError as err:
        print("error: cannot read template: %s" % err, file=sys.stderr)
        return 2

    scenes = available_scenes(stats)
    copy, problems = build_copy(stats, custom, scenes, args.public, args.hide_schedule)
    if problems:
        print("error: copy.json needs fixing:", file=sys.stderr)
        for p in problems:
            print("  - " + p, file=sys.stderr)
        return 1

    payload = {
        "meta": {"period": stats["meta"]["period"]["label"], "days": stats["meta"]["period"]["days"],
                 "cut": "public" if args.public else "private"},
        "scenes": scenes,
        "copy": copy,
        "data": build_view(stats, args.public, args.hide_schedule),
    }
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    page = template.replace("/*__FONT_CSS__*/", font_css()).replace("__RECAP_DATA__", blob)
    out = os.path.abspath(os.path.expanduser(args.out))
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(page)
    print("wrote %s (%s cut, %d scenes, %d KB)"
          % (out, payload["meta"]["cut"], len(scenes), os.path.getsize(out) // 1024), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
