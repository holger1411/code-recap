# Copy guide

`copy.json` holds the words of the recap. It is one object keyed by scene. Each scene
takes up to three fields: `kicker`, `headline`, `body`. Any field you leave out falls
back to a built-in default, so a partial file is fine.

```json
{
  "tokens": {
    "kicker": "Tokens",
    "headline": "We moved a *small library*.",
    "body": "I wrote {{tokens.output|compact}} new tokens for you, about {{tokens.novels_written|int}} novels' worth."
  }
}
```

## Placeholders

Write every number as `{{path.in.stats|format}}`. The path is the location of the value
in `stats.json`; list items are addressed by index (`{{models.list.1.label}}`).

| Format | Input | Output |
|---|---|---|
| `int` | 77262 | 77,262 |
| `compact` | 13147413604 | 13.1B |
| `pct` | 0.54 | 54% |
| `duration` | 681 (minutes) | 11h 21m |
| `hour` | 9 | 09:00 |
| `round` | 157.8 | 158 |
| `x` | 2.4 | 2.4× |
| *(none)* | text or a whole number | as is |

The build stops with an error when a text contains a digit or a spelled-out number
("thirty days", "three projects") outside a placeholder, when a path does not exist, or
when a public text points at something private. Fix the text; do not work around the
check. Any value in `stats.json` can be used, including ones not shown in the examples,
such as `{{meta.period.days|int}}`.

## Emphasis

`*word*` sets a word in the accent color and italic. Use it once per headline, on the
word that carries the point. `**word**` is bold and belongs in body text, rarely.

## Public variants

The public cut removes project names, session titles, skill and server names and prompt
quotes. A text that uses one of those, as a placeholder or in your own words ("we both
know which word"), needs a second version. Texts without anything private need none; the
public cut then uses the same text.

```json
"body": "{{projects.top}} got the most attention, with {{projects.top_share|pct}} of your prompts.",
"body_public": "Your favourite got {{projects.top_share|pct}} of your prompts."
```

The public cut also leaves out anything that shows *when* in the day someone works:
`activity.by_hour`, `activity.claude_by_hour`, `activity.matrix`, `activity.peak_hour`,
`activity.day_starts_at_hour` and `claude.quiet_hours`. A text that names the busiest
hour needs a `_public` variant too. Single moments (`activity.first_prompt.time`,
`activity.last_prompt.time`) and shares (`activity.early_share`) are fine.

Private paths are: `projects.list`, `projects.top`, everything ending in `.title` or
`.project`, `prompts.top_words`, `prompts.top_repeated`, `prompts.longest_excerpt`,
`skills.top`, `mcp.top`, `mcp.servers_unused`, `subagents.types`, `habits.slash_commands`.

## Scenes

The card already shows the numbers listed under "On the card". Do not repeat the big
number in the headline; say what it means.

| Scene | On the card | The text should |
|---|---|---|
| `intro` | period | open; keep it short |
| `tokens` | total tokens, tokens written, cache share, a size comparison | give the size a meaning |
| `calendar` | a heatmap of every day, active days, longest streak, biggest day | name the pattern: breaks, streaks, one huge day |
| `clock` | private: prompts per hour against Claude's activity per hour, busiest hour, earliest or latest prompt, share of unattended work. Public: only the earliest and the latest prompt | say what kind of schedule this is; in the public variant do not describe the day hour by hour |
| `time` | hours of work, sessions, prompts, longest run on one prompt | put the hours in proportion |
| `projects` | top five projects by prompts, project count, new repositories | name the favourite (private) |
| `git` | commits, share co-authored by Claude, lines added and removed | talk about shipping |
| `models` | share of tokens per model | name the workhorse |
| `tools` | top five tools, top three shell commands | talk about how much happens per prompt |
| `kit` | skills used, MCP servers used out of those connected | point at the gap or the habit |
| `agents` | subagents sent out, their share of tokens, most at once | describe the scale of delegation |
| `words` | most repeated prompt (private) or typical prompt length, please, thanks, prompts sent mid-task | be a little cheeky |
| `friction` | usage limits hit, context compactions, failed tool calls, "You're absolutely right" count | be honest and light |
| `archetype` | the type, three supporting numbers | one sentence on why this type fits |
| `summary` | six key numbers, the type, a strip of daily activity | this is the share card: a plain first-person title |

A scene is left out when there is no data for it. Text for a scene that is not shown is
ignored.

## Voice

- Claude speaks to the user. "You" for what they did, "I" for what Claude did, "we" for
  what was built together. The summary card is the exception: it is the user's own post,
  so it is in the first person ("My 30 days with Claude Code", with the number as a
  placeholder).
- Short. A headline is a handful of words. A body is one or two sentences and must fit
  three lines on a phone.
- Specific beats clever. Find the two or three things in `stats.json` that are unusual
  for this person: a single day that dwarfs the rest, prompts at four in the morning,
  twenty servers connected and three in use, one word of thanks in a month. Build the
  texts around those.
- Tease, do not mock. The reader should grin and want to post it.
- No exclamation marks, no emoji, no hashtags.
- Do not explain how a number was measured. If a number needs a caveat to be honest,
  put the caveat in the body in plain words.
- Do not claim more than the data says. "The longest run on a single prompt" is
  measured. "You never sleep" is not.

## Archetypes

`stats.json` picks one of these from scores; do not override it.

| Type | Earned by |
|---|---|
| The Orchestrator | many subagents, a large share of tokens spent by them, many at once |
| The Shipper | many commits |
| The Marathoner | long runs on one prompt, many hours |
| The Juggler | many projects |
| The Toolsmith | many MCP servers and skills in real use |
| The Delegator | many tool calls per prompt |
| The Early Bird | a large share of prompts in the early hours |
| The Night Owl | a large share of prompts late at night |
| The Conversationalist | many prompts per session, few tool calls |

`archetype.runner_up` is the second strongest; "with a streak of ..." works well.
