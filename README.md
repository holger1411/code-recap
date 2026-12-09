# Code Recap

Your last 30 days with Claude Code as an animated story, a video for LinkedIn or X,
and a share image. Like the year-in-review your music app sends you, but for the work
you did with Claude Code, and built entirely on your own machine.

![Four cards from a recap built from invented sample data](docs/demo.png)

> Unofficial. This is a community project. It is not made, endorsed or supported by
> Anthropic. "Claude" and "Claude Code" are trademarks of Anthropic.

## What you get

| File | What it is |
|---|---|
| `recap.html` | the full story for yourself: 15 animated cards, with project names. Each card stays long enough to read; click to move on, hold to pause |
| `recap-public.html` | the same story without names or quotes, safe to share |
| `recap.mp4` | the public story as a 1080×1920 video, no audio. `--pace` sets how long each card stays |
| `recap-share.png` | the summary card as an image |

The cards cover tokens, active days and streaks, your daily clock, hours of work,
projects, commits, models, tools, skills and MCP servers, subagents, your prompting
habits, the rough edges (usage limits, compactions, failed tool calls) and a "type"
such as *The Shipper* or *The Night Owl*.

<img src="docs/share-card.png" alt="The summary card, built from invented sample data" width="300">

## Quick start

1. **Install** the plugin in Claude Code:

   ```
   /plugin marketplace add holger1411/code-recap
   /plugin install code-recap@code-recap
   ```

2. **Run** it in any Claude Code session:

   ```
   /recap
   ```

   (If another plugin also has a `/recap`, use `/code-recap:recap`.)
   Claude asks two short questions (may it read the wording of your prompts, and do
   you want a video), measures your usage, writes the texts and builds the files.
   This takes a few minutes; the video adds a few more.

3. **Open** `~/claude-recap/<date>/recap.html` in your browser. Click to move on, hold
   or press space to pause. To share, post `recap.mp4` or `recap-share.png`, or send
   `recap-public.html`.

Options: `/recap --days 14` for a shorter period, `/recap --no-video` to skip the video,
`/recap --no-prompt-text` to keep the wording of your prompts out of the analysis.

No plugin? Paste the prompt from [PROMPT.md](PROMPT.md) into Claude Code instead.

## Requirements

- Claude Code with at least a few days of use on this machine
- Python 3.9 or newer (standard library only, nothing to install)
- For the video and the image: a Chromium-based browser (Chrome, Edge, Brave, Chromium)
  and [ffmpeg](https://ffmpeg.org). Without them you still get both HTML files; the
  story plays by itself, so you can record your screen.

Developed and tested on macOS. Linux and Windows paths are implemented but untested;
reports are welcome.

## Privacy

- **Nothing is uploaded.** The scripts make no network requests. The page embeds its
  font and loads nothing from the internet. On macOS and Linux the renderer talks to
  the browser through private pipes, not a network port.
- The collector reads the transcripts Claude Code already keeps in `~/.claude/projects`
  plus `~/.claude/history.jsonl`, and runs read-only `git log` in your project folders.
- `stats.json` and `recap.html` contain project names, session titles and short prompt
  excerpts. Keep them to yourself. `/recap` writes outside of any repository for that
  reason.
- The public cut is built from an allowlist: project names become "Project 1", and
  skill names, MCP server names, session titles, prompt quotes, private script names
  and unrecognised model ids are left out of the page source entirely, not just hidden.
- The public cut does not show when in the day you work: no hour-by-hour chart, only
  your earliest and your latest prompt. `build.py --hide-schedule` does the same for
  the private cut.
- Run with `--no-prompt-text` and the wording of your prompts is never analysed.

## Why 30 days

Claude Code deletes transcripts after 30 days by default (`cleanupPeriodDays`). A recap
should only show periods it can cover completely, so the default period is the last 30
days, which every user has. If you raised the retention you can ask for more:
`/recap --days 90`. If you lowered it, the period is shortened and the recap says so.

## How the numbers are made

Three scripts, each usable on its own:

```bash
python3 skills/recap/scripts/collect.py --out stats.json        # measure
python3 skills/recap/scripts/build.py --stats stats.json --copy copy.json --out recap.html
python3 skills/recap/scripts/render.py recap.html --out recap.mp4 --png share.png
```

- **Scripts own every number.** Claude writes only the texts, with placeholders such as
  `{{tokens.total|compact}}`. The build fails if a text contains a digit typed by hand.
- **Tokens are counted once per response.** Claude Code writes one line per content
  block and repeats the usage on each. Summing lines roughly doubles the total, which
  is why this figure can be about half of what other tools report. The total includes
  cache reads; the card shows the share.
- **Prompts** are what you typed, including messages sent while Claude was still
  working. Messages from hooks, skills, other sessions and headless runs do not count.
  The result is cross-checked against `history.jsonl`.
- **Hours of work** counts time with activity at most five minutes apart. Subagent
  time is reported separately.
- **Commits** come from `git log` in the folders you worked in; "with Claude" means a
  `Co-Authored-By: Claude` trailer.
- **Your type** is the highest of nine scores computed from the same data.

The thresholds are constants at the top of `collect.py`; `examples/sample-stats.json`
shows every field the collector writes.

## Try it without your own data

```bash
python3 tests/fake_data.py /tmp/fake-claude
python3 skills/recap/scripts/collect.py --claude-dir /tmp/fake-claude --out /tmp/stats.json
python3 skills/recap/scripts/build.py --stats /tmp/stats.json --out /tmp/recap.html
```

`examples/sample-stats.json` is the output of exactly that: invented projects, invented
prompts.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## Design

Warm paper tones, a serif for headlines, one accent color. The look is inspired by
Claude's, but uses no Anthropic logo or proprietary font: headlines are set in
[Newsreader](https://github.com/productiontype/Newsreader) (SIL Open Font License).

## License

MIT, see [LICENSE](LICENSE). The bundled font is licensed under the SIL Open Font
License 1.1.
