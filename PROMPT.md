# Run it without installing the plugin

Paste this into Claude Code. It downloads the repository to a temporary folder and
follows the same steps as `/recap`.

```text
Build my Claude Code recap.

1. Clone https://github.com/holger1411/code-recap into a temporary folder (not into my
   current project).
2. Read skills/recap/SKILL.md in that clone and follow it exactly. Wherever it says
   ${CLAUDE_SKILL_DIR}, use the clone's skills/recap folder.
3. Write all output to ~/claude-recap/<today's date>/ and nowhere else.

Rules: every number must come from the scripts; do not count or estimate anything
yourself. Make no network requests besides the clone. Do not read my transcripts
directly; work from stats.json.
```

If you would rather not let Claude clone anything, clone the repository yourself and
replace step 1 with the path to your copy.
