#!/usr/bin/env python3
"""Turn collect.py output into stats, a digest for the agent, and the Wrapped page.

  build.py stats  --out DIR host1.json [host2.json ...]   -> DIR/stats.json, DIR/digest.md
  build.py render DIR [--story DIR/story.json]            -> DIR/wrapped.html
"""
import argparse
import json
import os
import random
import re
import statistics
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from collect import SKILL_CALL, is_automated, is_injected  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = os.path.join(HERE, "..", "assets", "template.html")

STOPWORDS = set("""
a about above after again all also am an and any are aren't as at be because been before being below between both
but by can can't could couldn't did didn't do does doesn't doing don't down during each few for from further had
hadn't has hasn't have haven't having he her here hers herself him himself his how i i'd i'll i'm i've if in into
is isn't it it's its itself just let's like me more most my myself no nor not now of off on once only or other our
ours ourselves out over own same she should shouldn't so some such than that that's the their theirs them themselves
then there there's these they this those through to too under until up very was wasn't we we're were weren't what
what's when where which while who whom why will with won't would wouldn't you you're your yours yourself yourselves
get got go make need want use one see also im dont its thats ok okay yeah yes it’s don’t i’m that’s can’t
think know way thing things still really maybe actually something sure going lets let well even much now right
should could would via etc i'll we'll you'll there's here's any all new now just
""".split())

TOOL_GROUPS = [
    ("Shell", ("Bash", "exec_command", "shell", "local_shell", "shell_command", "exec:exec_command", "write_stdin", "exec:write_stdin")),
    ("Edit files", ("Edit", "MultiEdit", "Write", "NotebookEdit", "apply_patch", "exec:apply_patch")),
    ("Read files", ("Read", "view_image", "exec:view_image")),
    ("Search code", ("Grep", "Glob", "LS")),
    ("Web", ("WebFetch", "WebSearch", "web_search", "exec:web__run", "web__run")),
    ("Subagents", ("Agent", "Task", "spawn_agent", "send_message", "wait_agent", "list_agents", "SendMessage")),
    ("Plans and todos", ("TodoWrite", "update_plan", "ExitPlanMode", "EnterPlanMode")),
]
SPAWN_TOOLS = {"Agent", "Task", "spawn_agent", "mcp__t3-code__delegate_task", "exec:mcp__t3_code__delegate_task"}
BORING_PROGRAMS = {"cd", "echo", "true", "false", "test", "[", "printf", "export", "source", "."}
EXT_LANG = {
    ".py": "Python", ".ts": "TypeScript", ".tsx": "TypeScript", ".js": "JavaScript", ".jsx": "JavaScript",
    ".mjs": "JavaScript", ".php": "PHP", ".vue": "Vue", ".rb": "Ruby", ".go": "Go", ".rs": "Rust",
    ".swift": "Swift", ".kt": "Kotlin", ".java": "Java", ".css": "CSS", ".scss": "CSS", ".html": "HTML",
    ".md": "Markdown", ".mdx": "Markdown", ".json": "JSON", ".yml": "YAML", ".yaml": "YAML", ".sql": "SQL",
    ".sh": "Shell", ".toml": "TOML", ".c": "C", ".cpp": "C++", ".h": "C", ".cs": "C#", ".dart": "Dart",
    ".svelte": "Svelte", ".astro": "Astro", ".lua": "Lua", ".ex": "Elixir", ".exs": "Elixir",
}
SECRET = re.compile(
    r"(sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[abp]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}"
    r"|eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+|[A-Za-z0-9+/]{40,}={0,2})"
)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


def redact(text):
    text = SECRET.sub("[redacted]", text or "")
    return EMAIL.sub("[email]", text)


def local(ts):
    return datetime.fromtimestamp(ts)


def norm(text):
    return re.sub(r"\s+", " ", text.lower()).strip()[:160]


def top(counter, n, key="name", value="count"):
    return [{key: k, value: v} for k, v in Counter(counter).most_common(n)]


def guess_name(inputs):
    try:
        name = subprocess.run(["git", "config", "--global", "user.name"], capture_output=True, text=True).stdout.strip()
        if name:
            return name.split()[0]
    except OSError:
        pass
    return (inputs[0].get("user") or "you").capitalize()


# ---------------------------------------------------------------- stats

def build_stats(inputs, name=None):
    sessions = [s for d in inputs for s in d["sessions"]]
    since = min(d["since"] for d in inputs)
    until = max(d["until"] for d in inputs)
    hosts = sorted({d["host"] for d in inputs})

    # ---- prompts: transcripts first, then T3, then history files, de-duplicated
    prompts, seen = [], defaultdict(list)
    commands = Counter()
    # text T3 says an agent wrote, even when it landed in a transcript's user slot
    agent_texts = {t for d in inputs for t in ((d.get("t3") or {}).get("agent_texts") or [])}

    def add(p, agent, project, source, session=None, title=None):
        text = (p.get("text") or "").strip()
        if is_injected(text) or is_automated(text):
            return
        m = SKILL_CALL.match(text)
        if m and len(text.split()) <= 2 and source == "history":
            commands[m.group(1)] += 1
            return
        key = norm(text)
        if key in agent_texts:
            return
        if any(abs(t - p["t"]) < 600 for t in seen[key]):
            return
        seen[key].append(p["t"])
        prompts.append({"t": p["t"], "text": text, "len": p.get("len", len(text)), "agent": agent,
                        "project": project, "source": source, "session": session, "title": title})

    for s in sessions:
        for p in s["prompts"]:
            add(p, s["agent"], s["project"], "transcript", s["id"], s.get("title"))
        commands.update(s.get("commands") or {})
    t3_threads, t3_prs = [], []
    for d in inputs:
        t3 = d.get("t3") or {}
        threads = {t["id"]: t for t in t3.get("threads", [])}
        t3_threads += t3.get("threads", [])
        t3_prs += t3.get("prs", [])
        for m in t3.get("messages", []):
            th = threads.get(m["thread"], {})
            prov = th.get("provider") or ""
            agent = "codex" if "codex" in prov else "claude-code" if "claude" in prov else prov or "t3"
            add(m, agent, th.get("project"), "t3", m["thread"], th.get("title"))
    for d in inputs:
        for p in d.get("history", []):
            add(p, p["agent"], p.get("project"), "history", p.get("session"))
    prompts.sort(key=lambda p: p["t"])

    # ---- activity minutes
    minute_agents = Counter()
    minutes_by_agent = defaultdict(set)
    for s in sessions:
        for m in s["minutes"]:
            minute_agents[m] += 1
            minutes_by_agent[s["agent"]].add(m)
    # prompts count as activity too (history-only months have no transcripts)
    for p in prompts:
        m = int(p["t"] // 60)
        if m not in minute_agents:
            minute_agents[m] += 0
    wall_minutes = len(minute_agents)
    agent_minutes = sum(len(s["minutes"]) for s in sessions)
    peak_minute, peak_parallel = max(minute_agents.items(), key=lambda kv: kv[1], default=(None, 0))

    # ---- days, streaks, months
    day_prompts = Counter(local(p["t"]).date() for p in prompts)
    day_minutes = Counter(local(m * 60).date() for m in minute_agents)
    active_days = sorted(set(day_prompts) | set(day_minutes))
    longest, run, best_end = 0, 0, None
    prev = None
    for d in active_days:
        run = run + 1 if prev and d - prev == timedelta(days=1) else 1
        if run > longest:
            longest, best_end = run, d
        prev = d
    streak = {"days": longest, "start": str(best_end - timedelta(days=longest - 1)) if best_end else None,
              "end": str(best_end) if best_end else None}

    busiest = None
    if day_prompts:
        bday, bcount = day_prompts.most_common(1)[0]
        day_ps = [p for p in prompts if local(p["t"]).date() == bday]
        proj = Counter(p["project"] for p in day_ps if p["project"]).most_common(3)
        busiest = {"date": str(bday), "prompts": bcount, "projects": [k for k, _ in proj],
                   "hours": round(day_minutes.get(bday, 0) / 60, 1)}

    months = []
    start = local(since).replace(day=1)
    cur = start
    while cur.timestamp() < until:
        key = cur.strftime("%Y-%m")
        months.append({"month": key, "label": cur.strftime("%b"),
                       "prompts": sum(v for d, v in day_prompts.items() if d.strftime("%Y-%m") == key),
                       "hours": round(sum(v for d, v in day_minutes.items() if d.strftime("%Y-%m") == key) / 60, 1)})
        cur = (cur.replace(day=28) + timedelta(days=4)).replace(day=1)
    if months and local(until - 1).date() > datetime.now().date():
        # drop future months in the current year
        months = [m for m in months if m["month"] <= datetime.now().strftime("%Y-%m")]

    # ---- rhythm
    heat = [[0] * 24 for _ in range(7)]
    for p in prompts:
        dt = local(p["t"])
        heat[dt.weekday()][dt.hour] += 1
    hours = [sum(heat[d][h] for d in range(7)) for h in range(24)]
    total_p = max(1, len(prompts))
    night = sum(hours[h] for h in (22, 23, 0, 1, 2, 3, 4)) / total_p
    morning = sum(hours[h] for h in (5, 6, 7, 8)) / total_p
    weekend = sum(sum(heat[d]) for d in (5, 6)) / total_p
    peak_hour = max(range(24), key=lambda h: hours[h]) if prompts else None
    weekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    peak_day = weekdays[max(range(7), key=lambda d: sum(heat[d]))] if prompts else None
    late = [p for p in prompts if local(p["t"]).hour < 5]
    latest = max(late, key=lambda p: (local(p["t"]).hour, local(p["t"]).minute), default=None)

    # ---- agents and models
    agents = {}
    for agent in sorted({s["agent"] for s in sessions} | {p["agent"] for p in prompts if p["agent"]}):
        ss = [s for s in sessions if s["agent"] == agent]
        tok = Counter()
        for s in ss:
            tok.update(s["tokens"])
        agents[agent] = {
            "sessions_led": sum(1 for s in ss if s["kind"] == "main"),
            "sessions_spawned": sum(1 for s in ss if s["kind"] != "main"),
            "prompts": sum(1 for p in prompts if p["agent"] == agent),
            "hours": round(len(minutes_by_agent[agent]) / 60, 1),
            "tokens": dict(tok),
        }
    models = Counter()
    for s in sessions:
        models.update(s["models"])
    models.pop("codex-auto-review", None)

    # ---- projects
    proj_minutes, proj_prompts, proj_sessions = Counter(), Counter(), Counter()
    for s in sessions:
        if s["kind"] == "automated":
            continue  # scripted `codex exec` runs aren't the user's projects
        proj_minutes[s["project"]] += len(s["minutes"])
        if s["kind"] == "main":
            proj_sessions[s["project"]] += 1
    for p in prompts:
        if p["project"]:
            proj_prompts[p["project"]] += 1
    proj_names = set(proj_minutes) | set(proj_prompts)
    proj_names.discard("unknown")
    # A project needs some of the user's own prompts to rank; otherwise long
    # unattended runs (release bots, scripted loops) top the list.
    project_count = len(proj_names)
    min_prompts = max(5, len(prompts) // 100)
    proj_names = {n for n in proj_names if proj_prompts[n] >= min_prompts}
    projects = sorted(
        ({"name": n, "hours": round(proj_minutes[n] / 60, 1), "prompts": proj_prompts[n], "sessions": proj_sessions[n]}
         for n in proj_names),
        key=lambda x: (x["hours"], x["prompts"]), reverse=True)

    # ---- tools
    tools, shell, git, files = Counter(), Counter(), Counter(), Counter()
    langs = Counter()
    for s in sessions:
        tools.update(s["tools"])
        shell.update(s["shell"])
        git.update(s["git"])
        for path, n in s["files"].items():
            files["%s/%s" % (s["project"], os.path.basename(path))] += n
            lang = EXT_LANG.get(os.path.splitext(path)[1].lower())
            if lang:
                langs[lang] += n
    tools.pop("exec", None) if any(k.startswith("exec:") for k in tools) else None
    groups = Counter()
    grouped = set()
    for label, names in TOOL_GROUPS:
        for n in names:
            if n in tools:
                groups[label] += tools[n]
                grouped.add(n)
    mcp = sum(v for k, v in tools.items() if "mcp__" in k and k not in grouped)
    if mcp:
        groups["MCP tools"] = mcp
    tool_total = sum(v for k, v in tools.items() if k not in ("wait", "sleep"))
    spawned = sum(v for k, v in tools.items() if k in SPAWN_TOOLS)
    for k in BORING_PROGRAMS:
        shell.pop(k, None)

    # ---- how they talk
    texts = [p["text"] for p in prompts]
    lengths = [len(t) for t in texts]
    words = Counter()
    for t in texts:
        t = re.sub(r"\[[^\]]*\]|<[^>]*>|https?://\S+|\S*[/\\]\S*|\S+\.(png|jpe?g|gif|pdf|md|json|tsx?|php)\b", " ", t)
        for w in re.findall(r"[a-z][a-z'’-]{2,}", t.lower()):
            if w not in STOPWORDS:
                words[w] += 1
    short = Counter(norm(t) for t in texts if 0 < len(t.split()) <= 4 and not SKILL_CALL.match(t))
    def count(pattern):
        rx = re.compile(pattern, re.I)
        return sum(1 for t in texts if rx.search(t))
    talk = {
        "words_typed": sum(len(t.split()) for t in texts),
        "avg_chars": round(statistics.mean(lengths)) if lengths else 0,
        "median_chars": round(statistics.median(lengths)) if lengths else 0,
        "please": count(r"\bplease\b|\bpls\b"),
        "thanks": count(r"\bthanks?\b|\bthank you\b|\bty\b|\bcheers\b"),
        "sorry": count(r"\bsorry\b"),
        "questions": count(r"\?\s*$"),
        "why": count(r"^\s*why\b"),
        "no_caps": sum(1 for t in texts if t == t.lower() and re.search(r"[a-z]", t)),
        "swears": count(r"\b(fuck\w*|shit\w*|wtf|damn|bloody|crap)\b"),
        "interrupts": sum(s["interrupts"] for s in sessions),
        "repeated_short": [{"text": k, "count": v} for k, v in short.most_common(8) if v > 1],
        "top_words": top(words, 30, "word"),
        "longest_chars": max((p["len"] for p in prompts), default=0),
    }

    # ---- T3
    t3 = None
    if t3_threads or t3_prs:
        states = Counter((p.get("state") or "unknown").lower() for p in t3_prs)
        t3 = {"threads": len(t3_threads),
              "threads_by_you": sum(1 for t in t3_threads if t.get("by") in ("user", None)),
              "threads_by_agents": sum(1 for t in t3_threads if t.get("by") == "agent"),
              "prs": len(t3_prs), "pr_states": dict(states),
              "pr_repos": top(Counter(p["repo"].split("/")[-1] for p in t3_prs), 6),
              "archived": sum(1 for t in t3_threads if t["archived"])}

    tokens = Counter()
    for s in sessions:
        tokens.update(s["tokens"])

    notes = []
    for d in inputs:
        oc = (d.get("notes") or {}).get("oldest_claude_transcript")
        if oc and oc > since + 86400 * 14:
            notes.append("Claude Code transcripts on %s only go back to %s (Claude Code deletes them after "
                         "cleanupPeriodDays, 30 by default). Earlier Claude Code work is counted from prompt history "
                         "only, without tool calls or tokens." % (d["host"], local(oc).strftime("%-d %B")))
        blocked = [s for s in d.get("sources") or [] if s["status"] in ("unreadable", "partial")]
        if blocked:
            notes.append("Some history on %s couldn't be read (%s), so it's missing here." % (
                d["host"], ", ".join("%s at %s" % (s["source"], s["path"].replace(d.get("home", "~"), "~"))
                                     for s in blocked)))
    sources = [dict(s, host=d["host"]) for d in inputs for s in d.get("sources") or []]

    first = prompts[0] if prompts else None
    return {
        "name": name or guess_name(inputs),
        "period": {"since": since, "until": until, "label": period_label(since, until)},
        "hosts": hosts,
        "generated_at": max(d["generated_at"] for d in inputs),
        "totals": {
            "prompts": len(prompts),
            "sessions_led": sum(1 for s in sessions if s["kind"] == "main"),
            "sessions_spawned": sum(1 for s in sessions if s["kind"] != "main"),
            "wall_hours": round(wall_minutes / 60, 1),
            "agent_hours": round(agent_minutes / 60, 1),
            "parallelism": round(agent_minutes / wall_minutes, 1) if wall_minutes else 0,
            "peak_parallel": peak_parallel,
            "peak_parallel_at": peak_minute * 60 if peak_minute else None,
            "active_days": len(active_days),
            "tool_calls": tool_total,
            "subagents_spawned": spawned,
            "tokens": dict(tokens),
            "tokens_total": sum(tokens.values()),
            "projects": project_count,
        },
        "agents": agents,
        "models": top(models, 8),
        "streak": streak,
        "busiest_day": busiest,
        "months": months,
        "rhythm": {"heat": heat, "hours": hours, "peak_hour": peak_hour, "peak_day": peak_day,
                   "night_share": round(night, 3), "morning_share": round(morning, 3), "weekend_share": round(weekend, 3),
                   "latest": {"t": latest["t"], "text": redact(latest["text"][:200])} if latest else None},
        "first_prompt": {"t": first["t"], "text": redact(first["text"][:200]), "project": first["project"]} if first else None,
        "projects": projects[:10],
        "tool_groups": top(groups, 8),
        "shell": top(shell, 12),
        "git": top(git, 8),
        "files": top(files, 10),
        "languages": top(langs, 8),
        "commands": top(commands, 12),
        "talk": talk,
        "t3": t3,
        "notes": notes,
        "sources": sources,
    }, prompts, sessions, t3_threads, t3_prs


def period_label(since, until):
    a, b = local(since), local(until - 1)
    if a.month == 1 and a.day == 1 and b.month == 12 and b.day == 31 and a.year == b.year:
        return str(a.year)
    if a.year == b.year:
        return "%s to %s" % (a.strftime("%-d %B"), b.strftime("%-d %B %Y"))
    return "%s to %s" % (a.strftime("%-d %B %Y"), b.strftime("%-d %B %Y"))


# ---------------------------------------------------------------- digest for the agent

def write_digest(path, stats, prompts, sessions, threads, prs):
    rnd = random.Random(7)
    out = []
    w = out.append
    w("# Wrapped digest: %s, %s\n" % (stats["name"], stats["period"]["label"]))
    w("Machines: %s\n" % ", ".join(stats["hosts"]))
    w("Read this, then write story.json (see SKILL.md). Quote only what appears here. "
      "Prompts are raw and may include private details; do not repeat secrets, emails, client names in a "
      "negative light, or anything embarrassing about other people.\n")
    for note in stats["notes"]:
        w("Note: %s\n" % note)
    w("## Sources read\n")
    for s in stats.get("sources", []):
        w("- %s: %s %s (%s%s)" % (s["host"], s["source"], s["path"], s["status"],
                                  ", %d files" % s["files"] if s["files"] else ""))
    w("")
    w("## Numbers\n```json\n%s\n```\n" % json.dumps({k: stats[k] for k in (
        "totals", "agents", "models", "streak", "busiest_day", "months", "projects", "tool_groups", "shell", "git",
        "languages", "commands", "t3")}, indent=1, default=str))
    rh = dict(stats["rhythm"])
    rh.pop("heat")
    w("## Rhythm\n```json\n%s\n```\n" % json.dumps(rh, indent=1))
    talk = dict(stats["talk"])
    w("## How they write prompts\n```json\n%s\n```\n" % json.dumps(talk, indent=1))

    titled = []
    for t in threads:
        if t.get("by") in ("user", None) and t.get("title") and t["title"] != "Deleted thread":
            titled.append((t["created"], t["project"], t["title"]))
    for s in sessions:
        if s["kind"] == "main" and s.get("title") and s["start"]:
            titled.append((s["start"], s["project"], s["title"]))
    titled = sorted(set(titled))
    if len(titled) > 500:
        titled = sorted(rnd.sample(titled, 500))
    if titled:
        w("## Thread titles (%d shown)\n" % len(titled))
        for ts, proj, title in titled:
            w("- %s [%s] %s" % (local(ts).strftime("%Y-%m-%d"), proj, title))
        w("")
    if prs:
        w("## Pull requests linked to threads\n")
        for p in sorted(prs, key=lambda p: p["t"]):
            w("- %s %s#%s %s (%s)" % (local(p["t"]).strftime("%Y-%m-%d"), p["repo"].split("/")[-1], p["number"],
                                       p.get("title") or "", p.get("state") or "?"))
        w("")

    def line(p):
        text = redact(re.sub(r"\s+", " ", p["text"]))[:280]
        return "- %s [%s] %s" % (local(p["t"]).strftime("%Y-%m-%d %H:%M"), p["project"] or "?", text)

    by_month = defaultdict(list)
    for p in prompts:
        by_month[local(p["t"]).strftime("%Y-%m")].append(p)
    w("## Prompt samples by month\n")
    for month in sorted(by_month):
        ps = by_month[month]
        sample = sorted(rnd.sample(ps, min(35, len(ps))), key=lambda p: p["t"])
        w("### %s (%d prompts)\n" % (month, len(ps)))
        out.extend(line(p) for p in sample)
        w("")
    if stats["busiest_day"]:
        day = stats["busiest_day"]["date"]
        ps = [p for p in prompts if local(p["t"]).strftime("%Y-%m-%d") == day]
        w("## Busiest day %s, first 40 prompts\n" % day)
        out.extend(line(p) for p in ps[:40])
        w("")
    w("## Longest prompts\n")
    out.extend(line(p) for p in sorted(prompts, key=lambda p: -p["len"])[:6])
    w("\n## Late-night prompts (00:00 to 04:59)\n")
    late = [p for p in prompts if local(p["t"]).hour < 5]
    out.extend(line(p) for p in sorted(rnd.sample(late, min(15, len(late))), key=lambda p: p["t"]))
    with open(path, "w") as fh:
        fh.write("\n".join(out) + "\n")


# ---------------------------------------------------------------- render

def render(directory, story_path=None):
    stats = json.load(open(os.path.join(directory, "stats.json")))
    story_path = story_path or os.path.join(directory, "story.json")
    story = json.load(open(story_path)) if os.path.exists(story_path) else {}
    payload = json.dumps({"stats": stats, "story": story}, ensure_ascii=False).replace("</", "<\\/")
    html = open(TEMPLATE).read()
    html = html.replace("/*__DATA__*/null", payload)
    html = html.replace("__TITLE__", "%s wrapped" % stats["period"]["label"])
    out = os.path.join(directory, "wrapped.html")
    with open(out, "w") as fh:
        fh.write(html)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("stats")
    a.add_argument("inputs", nargs="+")
    a.add_argument("--out", required=True)
    a.add_argument("--name")
    r = sub.add_parser("render")
    r.add_argument("dir")
    r.add_argument("--story")
    args = ap.parse_args()
    if args.cmd == "stats":
        inputs = [json.load(open(p)) for p in args.inputs]
        os.makedirs(args.out, exist_ok=True)
        stats, prompts, sessions, threads, prs = build_stats(inputs, args.name)
        with open(os.path.join(args.out, "stats.json"), "w") as fh:
            json.dump(stats, fh, indent=1, default=str)
        write_digest(os.path.join(args.out, "digest.md"), stats, prompts, sessions, threads, prs)
        t = stats["totals"]
        print("%d prompts, %d sessions led, %.0f hours -> %s/stats.json, %s/digest.md" % (
            t["prompts"], t["sessions_led"], t["wall_hours"], args.out, args.out))
    else:
        print(render(args.dir, args.story))


if __name__ == "__main__":
    main()
