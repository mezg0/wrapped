---
name: wrapped
description: Builds a "Wrapped"-style year in review of the user's coding-agent history. It always reads both Claude Code and Codex history (every profile on the machine), whichever harness it runs in, plus T3 Code threads (prompts, sessions, tools, models, projects, tokens, PRs), works out the stats, writes the story bits (themes, moments, personality) and renders a scroll-through HTML page. Use when the user runs /wrapped, or asks for their wrapped, year in review, recap or stats of their agent, Claude Code, Codex or T3 threads, for any period ("my 2026 wrapped", "wrapped for November").
---

# Wrapped

Goal: one self-contained page, `wrapped.html`, that tells the user the story of
their period with coding agents. The numbers come from the scripts. You write the
interpretation: a headline, themes, moments and a personality. Each one has to
be grounded in the digest.

Everything runs locally and read-only against the agents' own files. The page
quotes the user's prompts, so treat it as private (see step 7).

Scripts live next to this file: `scripts/collect.py`, `scripts/build.py`,
`assets/template.html`. Use Python 3.9 or newer with the standard library only.

## 1. Pick the period and folder

- Default: this calendar year, `--since YYYY-01-01 --until <next year>-01-01`.
- "November" means `--since 2026-11-01 --until 2026-12-01`. `--until` is the day
  after the last day.
- Output folder: `~/wrapped/<label>/`, for example `~/wrapped/2026/` or
  `~/wrapped/2026-11/`. Create it if needed.

## 2. Collect from each machine

On this machine:

```sh
python3 <skill>/scripts/collect.py --since 2026-01-01 --until 2027-01-01 --out ~/wrapped/2026/$(hostname -s).json
```

It always reads **both Claude Code and Codex**, whichever harness you're
running in. It finds every data folder each tool has used on the machine:

- Claude Code: `~/.claude`, `$CLAUDE_CONFIG_DIR` and any `~/.claude-*` profile
  (transcripts in `projects/`, plus `history.jsonl`).
- Codex: `~/.codex`, `$CODEX_HOME` and any `~/.codex-*` profile (`sessions/`,
  `archived_sessions/`, `history.jsonl`, `session_index.jsonl`).
- T3 Code: `~/.t3/userdata/statev2.sqlite`.

If a session appears in two profiles, it is counted once. To point at folders
it can't find, pass `--claude-dir` or `--codex-dir`; each can be repeated. It
takes seconds, even with several GB of transcripts.

It prints one line per source: `ok`, `missing`, `partial` or `unreadable`.
**Check that list before going on.**

- `unreadable` or `partial` usually means your harness's sandbox blocked another
  tool's folder. For example, Codex may block `~/.claude`, or Claude Code's
  sandbox may block `~/.codex`. Re-run the same command with sandbox escalation
  or outside the sandbox: Codex's escalated-permissions request, or Claude
  Code's approval to run without the sandbox. Don't continue with half the
  history without telling the user.
- If the script can't write to `~/wrapped/` because the sandbox is read-only or
  limited to the workspace, ask for the same escalation rather than moving the
  output somewhere odd.
- `missing` is fine. It just means the user doesn't use that tool here.

If the user works on other machines and they're reachable over SSH (they say
so, or your machine notes list them), collect there too. Pipe the script over
SSH so nothing needs installing:

```sh
ssh -o BatchMode=yes -o ConnectTimeout=10 <host> python3 - --since 2026-01-01 --until 2027-01-01 \
  < <skill>/scripts/collect.py > ~/wrapped/2026/<host>.json
```

If a machine is unreachable, skip it and say so in your reply. Don't ask the
user to fix SSH mid-task.

## 3. Build the stats and digest

```sh
python3 <skill>/scripts/build.py stats --out ~/wrapped/2026 ~/wrapped/2026/*.json [--name "Sam"]
```

This merges the machines and removes duplicate prompts: the same prompt often
appears in a transcript, in T3 and in a history file. It writes:

- `stats.json`: everything the page shows.
- `digest.md`: the numbers, then thread titles, linked PRs, prompts sampled by
  month, the busiest day, the longest prompts and late-night prompts. This is
  your source for the story.

The name defaults to the first word of `git config user.name`.

## 4. Read the digest, then write `story.json`

Read all of `digest.md`. Look for what the period was actually about: the
projects that dominated, what changed month to month, recurring habits, turning
points, funny or telling prompts. Then write `~/wrapped/<label>/story.json`:

```json
{
  "headline": "One sentence for the cover.",
  "archetype": {"name": "The Conductor", "description": "Two sentences on why, citing real behaviour."},
  "themes": [
    {"title": "Short title", "description": "One or two sentences."}
  ],
  "moments": [
    {"date": "2026-10-03", "title": "Short title", "description": "One or two sentences."}
  ],
  "captions": {"totals": "", "parallel": "", "agents": "", "months": "", "busiest": "", "rhythm": "", "projects": "", "toolbox": "", "tokens": "", "talk": ""},
  "closing": "One line for the last slide."
}
```

- 3 to 5 themes and 4 to 7 moments, in date order. Captions are optional one-liners
  added under a slide's numbers. Leave out any you have nothing specific to say for.
- **Grounded.** Every claim, date and number must come from the digest or
  `stats.json`. Quotes must be exact, typos included, or paraphrased without
  quote marks. Check weekdays with a date tool, not from memory.
- **Private.** No secrets, emails, phone numbers, addresses or money details.
  Nothing unkind about named people (clients, colleagues, family). Leave out
  health, relationship or HR matters unless the user clearly made them part of
  their year and they're harmless. If unsure, leave it out.
- **Agent-written text isn't theirs.** Delegated briefs, subagent reports and
  thread notifications are mostly filtered out already. If one slips into the
  digest (it reads like a brief: "You own...", "Act as..."), don't quote it as the
  user's words.
- **Tone:** warm, specific and a little teasing, like a friend who read the
  logs. Write a caption for most slides, and make about half of them a dry,
  one-line joke built on a real number or quote, for example "grep narrowly
  beat git. Most of the job is finding the thing." or "A Saturday,
  traditionally a day of rest." Never punch down and never joke about named
  people. Don't explain the joke or pile on more than one per caption. The
  joke can be playful, but any fact in it must be true, and it has to make
  sense to someone reading only that slide. If it needs explaining, cut it.
  Use plain words and sentence case, and avoid hype. Personality names should
  be earned by the data ("The Conductor", "The Night Shift", "The
  Perfectionist"), not generic.
- `stats.json` notes (for example, Claude Code's 30-day transcript cleanup)
  are for you, not the page. Don't put them in the story; mention them in
  your reply instead (step 7).

## 5. Render

```sh
python3 <skill>/scripts/build.py render ~/wrapped/2026
```

This writes `~/wrapped/2026/wrapped.html`: one file, no network needed, with
light and dark modes. It plays like a story: one slide at a time, tap or click
the right side (or press →) to advance, with progress segments at the top.
`#<slide-id>` in the URL opens a given slide, which helps with screenshots. It
works without `story.json` too; the story slides are then left out.

## 6. Check it

If you have a browser tool (agent-browser, preview tools, Playwright), screenshot a
few slides at desktop and about 390px wide. Fix any story text that is too long
for its slide and re-render. Without a browser, at least confirm the render
succeeded and the file opens.

## 7. Hand it over

- Give the path to `wrapped.html`. Show it inline if your host can render HTML.
- In your reply, include the 3 or 4 most interesting findings, the machines
  and tools covered (from the source list), and any machines or sources you
  skipped or couldn't read.
- If `stats.json` notes that Claude Code transcripts were cut short, tell the user
  once that raising `cleanupPeriodDays` in `~/.claude/settings.json` (for example
  to 400) keeps a full year for next time.
- The page contains their prompts and project names. Don't publish it, upload it
  or put it at a shareable URL unless they ask. If they want to share it, offer to
  remove quotes and anything client-specific first.
