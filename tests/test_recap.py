"""Tests for the collector and the page builder. Standard library only:

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import copy
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "skills", "recap", "scripts"))

import build      # noqa: E402
import collect    # noqa: E402
import fake_data  # noqa: E402


def run_quiet(func, argv):
    err = io.StringIO()
    with redirect_stderr(err):
        code = func(argv)
    return code, err.getvalue()


class CollectSmallScenario(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = os.path.join(cls.tmp.name, "claude")
        cls.day = (datetime.now() - timedelta(days=2)).replace(hour=0, minute=0, second=0, microsecond=0)
        cls.expected = fake_data.make_small(cls.root, cls.day)
        cls.out = os.path.join(cls.tmp.name, "stats.json")
        code, cls.log = run_quiet(collect.main, ["--claude-dir", cls.root, "--out", cls.out, "--jobs", "1"])
        assert code == 0, cls.log
        with open(cls.out, encoding="utf-8") as fh:
            cls.stats = json.load(fh)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_tokens_are_counted_once_per_response(self):
        # Each response is written as several lines that repeat the same usage.
        tok = self.stats["tokens"]
        self.assertEqual(tok["input"], self.expected["tokens_input"])
        self.assertEqual(tok["output"], self.expected["tokens_output"])
        self.assertEqual(tok["cache_read"], self.expected["tokens_cache_read"])
        self.assertEqual(tok["cache_write"], self.expected["tokens_cache_write"])
        self.assertEqual(tok["total"], sum(self.expected[k] for k in
                                           ("tokens_input", "tokens_output", "tokens_cache_read", "tokens_cache_write")))

    def test_only_human_prompts_are_counted(self):
        # Typed and mid-turn prompts count; peer messages, skill text and SDK prompts do not.
        self.assertEqual(self.stats["totals"]["prompts"], self.expected["prompts"])
        self.assertEqual(self.stats["habits"]["mid_turn_prompts"], 1)
        self.assertEqual(self.stats["totals"]["sessions_human"], self.expected["sessions_human"])
        self.assertEqual(self.stats["totals"]["sessions_headless"], self.expected["sessions_headless"])

    def test_prompts_match_history(self):
        cov = self.stats["meta"]["coverage"]
        self.assertTrue(cov["complete"])
        self.assertEqual(cov["history_prompts"], cov["transcript_prompts"])

    def test_tools_skills_and_mcp(self):
        s = self.stats
        self.assertEqual(s["tools"]["total"], self.expected["tool_calls"])
        self.assertEqual(s["skills"]["top"], [{"name": "tdd", "count": 1}])
        self.assertEqual(s["mcp"]["servers_used"], 1)
        # "claude.ai Gmail" and "claude_ai_Gmail" are one server, plus weather and notes.
        self.assertEqual(s["mcp"]["servers_connected"], 3)
        self.assertEqual(s["tools"]["files_created"], 1)
        self.assertEqual(s["tools"]["lines_written"], 3)

    def test_subagents(self):
        sub = self.stats["subagents"]
        self.assertEqual(sub["spawned"], 1)
        self.assertEqual(sub["tokens"], self.expected["subagent_tokens"])
        self.assertEqual(sub["peak_parallel"], 2)

    def test_projects_skip_scratch_folders(self):
        self.assertEqual(self.stats["projects"]["count"], self.expected["projects"])
        names = [p["name"] for p in self.stats["projects"]["list"]]
        self.assertIn("atlas", names)
        self.assertNotIn("scratch & temp folders", names)

    def test_small_signals(self):
        s = self.stats
        self.assertEqual(s["claude"]["absolutely_right"], 1)
        self.assertEqual(s["friction"]["interrupts"], 1)
        self.assertEqual(s["friction"]["tool_errors"], 1)
        self.assertEqual(s["sessions"]["compactions"], 1)
        self.assertEqual(s["prompts"]["please"], 1)
        self.assertEqual(s["prompts"]["thanks"], 1)
        self.assertEqual(s["prompts"]["top_repeated"][0], {"text": "continue", "count": 2})
        self.assertEqual(s["activity"]["latest_night"]["time"], "23:30")
        self.assertEqual(s["activity"]["last_prompt"]["time"], "23:30")
        self.assertEqual(s["activity"]["first_prompt"]["time"], "10:00")

    def test_no_prompt_text_keeps_words_out(self):
        out = os.path.join(self.tmp.name, "quiet.json")
        code, log = run_quiet(collect.main, ["--claude-dir", self.root, "--out", out, "--jobs", "1", "--no-prompt-text"])
        self.assertEqual(code, 0, log)
        with open(out, encoding="utf-8") as fh:
            raw = fh.read()
        self.assertNotIn("importer", raw)       # from a prompt and from a session title
        self.assertNotIn("top_words", raw)

    def test_period_is_capped_by_retention(self):
        with open(os.path.join(self.root, "settings.json"), "w") as fh:
            json.dump({"cleanupPeriodDays": 7}, fh)
        try:
            out = os.path.join(self.tmp.name, "short.json")
            code, log = run_quiet(collect.main, ["--claude-dir", self.root, "--out", out, "--jobs", "1", "--days", "30"])
            self.assertEqual(code, 0, log)
            self.assertIn("shortening the period", log)
            with open(out, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["meta"]["period"]["days"], 7)
        finally:
            os.remove(os.path.join(self.root, "settings.json"))

    def test_until_cannot_reach_past_what_is_kept(self):
        long_ago = (datetime.now() - timedelta(days=45)).strftime("%Y-%m-%d")
        code, log = run_quiet(collect.main, ["--claude-dir", self.root, "--out", self.out + ".x", "--until", long_ago])
        self.assertEqual(code, 2)
        self.assertIn("only kept for 30 days", log)
        recent = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        out = os.path.join(self.tmp.name, "until.json")
        code, log = run_quiet(collect.main, ["--claude-dir", self.root, "--out", out, "--jobs", "1", "--until", recent])
        self.assertEqual(code, 0, log)
        with open(out, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["meta"]["period"]["days"], 29)

    def test_missing_directory_is_a_clear_error(self):
        code, log = run_quiet(collect.main, ["--claude-dir", os.path.join(self.tmp.name, "nope"), "--out", self.out])
        self.assertEqual(code, 2)
        self.assertIn("no Claude Code transcripts found", log)


class Helpers(unittest.TestCase):
    def test_older_transcripts_keep_their_prompts_next_to_a_queued_one(self):
        # No promptSource anywhere (an older version), plus one prompt queued mid-turn.
        with tempfile.TemporaryDirectory() as tmp:
            s = fake_data.Session(tmp, "/home/demo/work/old")
            now = datetime.now().timestamp() - 3600
            for i in range(3):
                s.prompt(now + i * 10, "prompt number %d" % i)
            for line in s.lines:
                del line["promptSource"]
            s.mid_turn_prompt(now + 40, "and one more")
            s.peer_message(now + 50, "hello")
            s.save()
            result = collect.parse_file((s.path, False))
        self.assertEqual(len(result["prompts"]), 4)

    def test_temp_folders(self):
        for path in ("/tmp/a", "/private/tmp/x/scratchpad", "/var/folders/yv/abc/T/x"):
            self.assertTrue(collect.is_temp_dir(path), path)
        for path in ("/home/me/code/tmp/shop", "/home/me/code/scratchpad-app", "/home/me/T/proj"):
            self.assertFalse(collect.is_temp_dir(path), path)

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_git_counts_only_my_commits(self):
        with tempfile.TemporaryDirectory() as repo:
            def git(*args):
                subprocess.run(["git", "-C", repo] + list(args), check=True, capture_output=True)
            git("init", "-q")
            git("config", "user.email", "me@example.com")
            git("config", "user.name", "Me")
            git("config", "commit.gpgsign", "false")
            for name, author, message in (
                    ("a.py", None, "mine\n\nCo-Authored-By: Claude <noreply@anthropic.com>"),
                    ("b.py", "Someone Else <else@example.com>", "theirs")):
                with open(os.path.join(repo, name), "w") as fh:
                    fh.write("x\ny\n")
                git("add", name)
                git("commit", "-q", "-m", message, *(["--author", author] if author else []))
            now = datetime.now().timestamp()
            stats = collect.git_stats(repo, now - 3600, now + 3600)
        self.assertEqual(stats["commits"], 1)
        self.assertEqual(stats["claude_commits"], 1)
        self.assertEqual(stats["lines_added"], 2)

    def test_model_labels(self):
        self.assertEqual(collect.model_label("claude-sonnet-4-20250514"), "Sonnet 4")
        self.assertEqual(collect.model_label("us.anthropic.claude-opus-4-1-20250805-v1:0"), "Opus 4.1")
        self.assertEqual(collect.model_label("claude-opus-5-5"), "Opus 5.5")
        self.assertEqual(collect.model_label("claude-fable-5-2"), "Fable 5.2")
        self.assertEqual(collect.model_label("claude-sonnet-4-5-20250929"), "Sonnet 4.5")
        self.assertEqual(collect.model_label("claude-3-5-sonnet-20241022"), "Sonnet 3.5")
        self.assertEqual(collect.model_label("some-other-model"), "some-other-model")

    def test_bash_head(self):
        self.assertEqual(collect.bash_head("cd /x && git status"), "git")
        self.assertEqual(collect.bash_head("FOO=1 npm test"), "npm")
        self.assertIsNone(collect.bash_head("for f in *; do echo $f; done"))

    def test_active_seconds_ignores_long_pauses(self):
        self.assertEqual(collect.active_seconds([0, 60, 120, 5000, 5030]), 150)

    def test_formatters(self):
        self.assertEqual(build.fmt_compact(13147413604), "13.1B")
        self.assertEqual(build.fmt_compact(256000), "256K")
        self.assertEqual(build.fmt_compact(9999), "9,999")
        self.assertEqual(build.fmt_pct(0.004), "<1%")
        self.assertEqual(build.fmt_duration(681), "11h 21m")


class BuildPage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = os.path.join(cls.tmp.name, "claude")
        fake_data.make_month(root, seed=11)
        cls.stats_path = os.path.join(cls.tmp.name, "stats.json")
        code, log = run_quiet(collect.main, ["--claude-dir", root, "--out", cls.stats_path, "--jobs", "1"])
        assert code == 0, log
        with open(cls.stats_path, encoding="utf-8") as fh:
            cls.stats = json.load(fh)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def build(self, copy=None, public=False):
        out = os.path.join(self.tmp.name, "out.html")
        argv = ["--stats", self.stats_path, "--out", out]
        if copy is not None:
            path = os.path.join(self.tmp.name, "copy.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(copy, fh)
            argv += ["--copy", path]
        if public:
            argv.append("--public")
        code, log = run_quiet(build.main, argv)
        page = ""
        if code == 0:
            with open(out, encoding="utf-8") as fh:
                page = fh.read()
        return code, log, page

    def payload(self, page):
        return json.loads(re.search(r'id="recap-data">(.*?)</script>', page, re.S).group(1))

    def test_default_copy_builds(self):
        code, log, page = self.build()
        self.assertEqual(code, 0, log)
        data = self.payload(page)
        self.assertIn("summary", data["scenes"])
        self.assertNotIn("git", data["scenes"])        # the invented projects are not repositories
        self.assertNotIn("{{", json.dumps(data["copy"]))

    def test_placeholders_are_filled_from_stats(self):
        code, log, page = self.build({"tokens": {"headline": "We used {{tokens.total|compact}} tokens."}})
        self.assertEqual(code, 0, log)
        self.assertEqual(self.payload(page)["copy"]["tokens"]["headline"],
                         "We used %s tokens." % build.fmt_compact(self.stats["tokens"]["total"]))

    def test_hand_typed_numbers_are_refused(self):
        code, log, _ = self.build({"tokens": {"headline": "We used 5 billion tokens."}})
        self.assertEqual(code, 1)
        self.assertIn("number typed by hand", log)

    def test_spelled_out_numbers_are_refused(self):
        code, log, _ = self.build({"intro": {"headline": "Thirty days, mostly after dark."}})
        self.assertEqual(code, 1)
        self.assertIn("spells out a number", log)
        code, log, _ = self.build({"intro": {"headline": "One streak, and someone to share it with."}})
        self.assertEqual(code, 0, log)

    def test_mistyped_placeholders_are_refused(self):
        code, log, _ = self.build({"tokens": {"headline": "We used {{tokens.total|Compact}} tokens."}})
        self.assertEqual(code, 1)
        self.assertIn("could not be read", log)

    def test_public_cut_drops_server_and_script_names_from_the_tool_card(self):
        stats = copy.deepcopy(self.stats)
        stats["tools"]["top"].insert(0, {"name": "mcp__acme_crm__search", "count": 10 ** 6})
        stats["tools"]["bash_top"].insert(0, {"name": "deploy-acme.sh", "count": 10 ** 6})
        self.assertNotIn("acme", json.dumps(build.build_view(stats, True)))
        self.assertIn("deploy-acme.sh", json.dumps(build.build_view(stats, False)))
        code, log, _ = self.build({"tools": {"body": "Mostly {{tools.top.0.name}}."}}, public=True)
        self.assertEqual(code, 1)

    def test_unknown_paths_and_scenes_are_refused(self):
        code, log, _ = self.build({"tokens": {"body": "{{tokens.nope}}"}, "bogus": {"headline": "x"}})
        self.assertEqual(code, 1)
        self.assertIn("no value at 'tokens.nope'", log)
        self.assertIn("unknown scenes: bogus", log)

    def test_public_cut_refuses_private_placeholders(self):
        copy = {"projects": {"body": "{{projects.top}} was your favourite."}}
        code, log, _ = self.build(copy, public=True)
        self.assertEqual(code, 1)
        self.assertIn("cannot appear in the public cut", log)
        copy["projects"]["body_public"] = "You had a favourite."
        code, log, page = self.build(copy, public=True)
        self.assertEqual(code, 0, log)
        self.assertEqual(self.payload(page)["copy"]["projects"]["body"], "You had a favourite.")

    def test_public_cut_contains_no_names(self):
        code, log, page = self.build(public=True)
        self.assertEqual(code, 0, log)
        blob = json.dumps(self.payload(page))
        for name in fake_data.PROJECTS + fake_data.SKILLS + ["github", "linear", "Work on"]:
            self.assertNotIn(name, blob)
        code, log, private = self.build()
        self.assertIn(self.stats["projects"]["top"], json.dumps(self.payload(private)))

    def test_public_cut_hides_unrecognised_model_ids(self):
        stats = copy.deepcopy(self.stats)
        secret = "arn:aws:bedrock:eu-west-1:123456789012:acme-internal-model"
        stats["models"]["list"].insert(0, {"id": secret, "label": secret, "share": 0.5, "tokens": 1})
        stats["models"]["top"] = secret
        view = build.build_view(stats, True)
        self.assertNotIn("acme", json.dumps(view))
        self.assertEqual(view["models"]["rows"][-1], {"name": "Other models", "v": 0.5})
        self.assertIn("acme", json.dumps(build.build_view(stats, False)))
        text = build.render_text("Mostly {{models.top}}.", stats, True, "test")
        self.assertEqual(text, "Mostly another model.")
        stats["subagents"]["models"] = [{"name": "acme-gateway/large", "count": 3}, {"name": "sonnet", "count": 2}]
        text = build.render_text("{{subagents.models.0.name}}, {{subagents.models.1.name}}", stats, True, "test")
        self.assertEqual(text, "another model, sonnet")

    def test_public_cut_holds_no_hour_by_hour_data(self):
        view = build.build_view(self.stats, True)
        self.assertEqual(set(view["clock"]), {"simple", "first", "last"})
        self.assertEqual(view["clock"]["first"], self.stats["activity"]["first_prompt"]["time"])
        self.assertIn("you", build.build_view(self.stats, False)["clock"])
        self.assertNotIn("you", build.build_view(self.stats, False, hide_schedule=True)["clock"])
        code, log, _ = self.build({"clock": {"body": "Busiest at {{activity.peak_hour|hour}}."}}, public=True)
        self.assertEqual(code, 1)
        self.assertIn("daily schedule", log)

    def test_markup_in_copy_is_escaped(self):
        code, log, page = self.build({"intro": {"headline": "<script>x</script> *hi*"}})
        self.assertEqual(code, 0, log)
        self.assertEqual(self.payload(page)["copy"]["intro"]["headline"], "&lt;script&gt;x&lt;/script&gt; <em>hi</em>")


if __name__ == "__main__":
    unittest.main()
