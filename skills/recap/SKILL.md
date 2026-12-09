---
name: recap
description: Build a personal "year in review"-style recap of the user's last 30 days with Claude Code - an animated story (HTML), an MP4 video for LinkedIn or X, and a share image - from the transcripts on their own machine. Every number is computed by bundled scripts and nothing is uploaded. Use for "/recap", "make my Claude Code recap", "my Claude wrapped", "how much did I use Claude Code this month", "turn my Claude Code stats into a video".
user-invocable: true
argument-hint: "[--days N] [--no-video] [--no-prompt-text]"
allowed-tools: Bash(python3 ${CLAUDE_SKILL_DIR}/scripts/*)
---

# Claude Code Recap

You build a recap of the user's recent work with Claude Code: a short animated story in
the style of the yearly reviews that music and fitness apps send out. Three bundled
scripts do the measuring and the rendering. Your part is the one thing a script cannot
do: write the text that makes this recap sound like it is about *this* person.

The split is strict, and it is what makes the result trustworthy:

- **Scripts own the numbers.** You never count, estimate or round anything yourself.
- **You own the words.** You write short texts that point at the numbers with
  placeholders. The build script fills them in and refuses text that contains a
  number typed by hand.

## What gets produced

All files go to `~/claude-recap/<today's date>/` (never into a git repository):

| File | What it is |
|---|---|
| `stats.json` | every measured number; contains project names and prompt excerpts |
| `copy.json` | the texts you wrote |
| `recap.html` | private cut: the full story, with project names and quotes |
| `recap-public.html` | public cut: no names, no quotes; safe to share |
| `recap.mp4` | the public cut as a 1080x1920 video |
| `recap-share.png` | the final card of the public cut as an image |

## Steps

### 1. Ask once, then go

Ask the user these two things in a single question round. If they already said to just
run it, use the defaults and do not ask.

1. **Prompt text.** May the script read the wording of their prompts to find things
   like their most repeated prompt, and include session titles? Default: yes. It stays
   on their machine either way; "no" means `--no-prompt-text`.
2. **Video.** Do they want the MP4 and the share image as well? Default: yes if a
   Chromium-based browser and ffmpeg are installed.

Tell them in one sentence that everything runs locally and nothing is uploaded.

### 2. Collect

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/collect.py --out ~/claude-recap/<date>/stats.json
```

Options: `--days N` (default 30), `--no-prompt-text`, `--no-git`, `--until YYYY-MM-DD`,
`--claude-dir PATH` (if the Claude Code data is not in `~/.claude`).
If `python3` does not exist on the machine, try `python`. Write every command with its
full paths; do not put paths into shell variables.

The script prints a short summary. Pass on anything it warns about, in particular:

- **A shortened period.** Claude Code deletes transcripts after 30 days unless the user
  changed `cleanupPeriodDays`. The script never reports on days it has no data for.
- **Missing days.** The script cross-checks the transcripts against `history.jsonl`. If
  it reports missing days, say so plainly; the recap is then incomplete.

Do not open the transcripts yourself. Everything you need is in `stats.json`.

### 3. Write the copy

Read `stats.json`, then read `${CLAUDE_SKILL_DIR}/reference/copy-guide.md` and write
`copy.json` next to it with your file-writing tool, not through the shell (the
placeholder braces trip shell safety checks). The guide lists every scene, what the card already shows, the
placeholder syntax and the tone. The short version:

- Three fields per scene: `kicker`, `headline`, `body`. Leave a field out to get the
  built-in default.
- Every number is a placeholder: `{{tokens.total|compact}}`, `{{git.claude_share|pct}}`.
  Never type a digit or spell a number out. The build fails if you do.
- Look for what is unusual about this person and say that. A recap that could belong
  to anyone is a failed recap.
- Write in English, in Claude's voice, speaking to the user: "you" and "we".
- Where a text names a project, a session or quotes a prompt, add a `<field>_public`
  variant without the name. The public cut uses it.

### 4. Build both cuts

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/build.py --stats ~/claude-recap/<date>/stats.json \
  --copy ~/claude-recap/<date>/copy.json --out ~/claude-recap/<date>/recap.html
python3 ${CLAUDE_SKILL_DIR}/scripts/build.py --stats ~/claude-recap/<date>/stats.json \
  --copy ~/claude-recap/<date>/copy.json --public --out ~/claude-recap/<date>/recap-public.html
```

The public cut never shows the hour-by-hour chart of the user's day, only their earliest
and latest prompt. If the user does not want the chart in their private cut either, add
`--hide-schedule` to the first command.

If the build lists problems with the copy, fix `copy.json` and run it again. Scenes
without data (no git history, no subagents, ...) are left out automatically.

### 5. Render the video (if wanted)

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/render.py ~/claude-recap/<date>/recap-public.html \
  --out ~/claude-recap/<date>/recap.mp4 --png ~/claude-recap/<date>/recap-share.png
```

By default the video gives each card the same reading time as the page, which makes it
about three minutes long. `--pace 0.5` halves the reading time (a little under two
minutes), which suits social feeds better; ask the user which they prefer if they have
not said. Rendering takes several minutes: it photographs the page frame by frame. It needs a
Chromium-based browser (Chrome, Edge, Brave, Chromium) and ffmpeg. If one is missing,
the script says which, and how to install it. Do not install anything without asking.
Without them the user can still open `recap-public.html` and record the screen; the
story plays by itself.

Always render from the **public** cut unless the user explicitly asks for a video with
names in it.

### 6. Check and hand over

- Look at `recap-share.png` yourself (it is an image; read it) and confirm the card is
  complete and nothing is cut off. If you rendered no video, open nothing; just say so.
- Tell the user where the files are, which cut is safe to post, and the three or four
  findings from their data that you found most striking.
- Remind them once that `stats.json` and `recap.html` contain project names and should
  not be shared or committed.

## Rules

- No network access. The scripts make none and you add none.
- Never write output into the current project or any git repository.
- Never state a number that is not in `stats.json`. If the user asks for something the
  data does not contain, say that it is not measured.
- Do not change the scripts or the template during a run to make a number look better.
- This tool is unofficial. Do not use Anthropic's logo, and do not describe the result
  as an official Anthropic or Claude product.
