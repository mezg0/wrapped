# Wrapped

A skill for Claude Code and Codex that turns your coding-agent history into a
Spotify Wrapped-style year in review: one self-contained HTML page you click
through like a story.

It reads Claude Code and Codex history (every profile on the machine) and T3
Code threads. From those it works out your prompts, threads, busiest days and
hours, projects, tools, models and tokens, and how many agents you ran at
once. The agent then reads a digest of your year and writes the story parts:
themes, moments, captions and a personality.

## Install

```sh
npx skills add mezg0/wrapped
```

Then ask your agent for your wrapped, or run `/wrapped`. You can ask for any
period, for example "my 2026 wrapped" or "wrapped for November".

## Privacy

Everything runs locally, read-only, with the Python 3.9+ standard library and
no network calls. The page quotes your prompts and names your projects, so it
stays on your machine unless you choose to share it.

## Licence

MIT
