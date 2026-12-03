#!/usr/bin/env python3
"""Scan this machine's Claude Code, Codex and T3 Code history into one JSON file.

Standard library only, so it can run on another machine with
`ssh host python3 - --since 2026-01-01 < collect.py > host.json`.

Reads (all optional, read-only):
  ~/.claude/projects/**/*.jsonl      Claude Code transcripts (kept ~30 days by default)
  ~/.claude/history.jsonl            Claude Code prompt history (kept much longer)
  ~/.codex/sessions, archived_sessions  Codex rollouts
  ~/.codex/history.jsonl             Codex prompt history
  ~/.codex/session_index.jsonl       Codex thread names
  ~/.t3/userdata/statev2.sqlite      T3 Code threads, messages and linked PRs
"""
import argparse
import json
import os
import re
import socket
import sqlite3
import sys
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone

HOME = os.path.expanduser("~")
PROMPT_CHARS = 600

# ---------------------------------------------------------------- helpers

def parse_ts(value):
    """ISO string, epoch seconds or epoch ms -> epoch seconds (float) or None."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return value / 1000 if value > 1e11 else float(value)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


_project_cache = {}


def project_of(cwd):
    """Best-effort repo name for a working directory."""
    if not cwd:
        return "unknown"
    if cwd in _project_cache:
        return _project_cache[cwd]
    name = None
    parts = cwd.rstrip("/").split("/")
    if "/.t3/scratch/" in cwd or "/Documents/Codex/" in cwd or cwd.startswith(("/tmp", "/private/tmp")):
        name = "scratch"
    if name is None:
        path = cwd
        while path and path != "/" and path != HOME:
            git = os.path.join(path, ".git")
            if os.path.isdir(git):
                name = os.path.basename(path)
                break
            if os.path.isfile(git):
                try:
                    with open(git) as fh:
                        target = fh.read().split("gitdir:", 1)[1].strip()
                    name = os.path.basename(target.split("/.git/")[0])
                except Exception:
                    name = os.path.basename(path)
                break
            path = os.path.dirname(path)
    if name is None and "worktrees" in parts:
        i = parts.index("worktrees")
        rest = parts[i + 1:]
        if "/.codex/worktrees/" in cwd and len(rest) >= 2:
            name = rest[1]
        elif rest and not re.search(r"\d{6}", rest[0]):
            name = rest[0]
        else:
            name = parts[i - 1].lstrip(".")
    if name is None:
        name = "~" if cwd.rstrip("/") == HOME else os.path.basename(cwd.rstrip("/"))
    _project_cache[cwd] = name
    return name


HEREDOC = re.compile(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?[^\n]*\n.*?\n\s*\1\s*(?=\n|$)", re.S)
QUOTED = re.compile(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"", re.S)
SHELL_WORDS = {"fi", "done", "}", "esac", "for", "if", "while", "until", "do", "then", "else", "elif", "case",
               "in", "function", "return", "local", "export", "set", "true", "false", "break", "continue"}
SEGMENT_SPLIT = re.compile(r"&&|\|\||;|\||\n")
ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def shell_programs(command):
    """Yield (program, git_subcommand_or_None) for each segment of a shell command."""
    if isinstance(command, list):
        command = " ".join(command[2:] if command[:2] in (["bash", "-lc"], ["zsh", "-lc"], ["bash", "-c"]) else command)
    if not isinstance(command, str):
        return
    command = HEREDOC.sub("", command[:8000])
    command = QUOTED.sub("''", command)
    for seg in SEGMENT_SPLIT.split(command):
        toks = seg.strip().lstrip("({!").split()
        while toks and (ENV_ASSIGN.match(toks[0]) or toks[0] in ("sudo", "time", "env", "exec", "command", "then", "do", "else", "nohup")):
            toks = toks[1:]
        if not toks:
            continue
        prog = os.path.basename(toks[0].strip("\"'`$()"))
        if not prog or not re.match(r"^[A-Za-z0-9_.+-]+$", prog) or prog in SHELL_WORDS:
            continue
        sub = None
        if prog == "git":
            rest = [t for t in toks[1:] if not t.startswith("-")]
            # skip `git -C path`
            if len(toks) > 2 and toks[1] == "-C":
                rest = [t for t in toks[3:] if not t.startswith("-")]
            sub = rest[0] if rest else None
        yield prog, sub


PATCH_FILE = re.compile(r"\*\*\* (?:Update|Add) File: ([^\n\\\"']+)")
EXEC_CMD = re.compile(r"exec_command\(\{\s*cmd\s*:\s*\"((?:[^\"\\]|\\.)*)\"")
EXEC_TOOL = re.compile(r"tools\.([A-Za-z_][A-Za-z0-9_]*)\(")
SYSTEM_BLOCK = re.compile(r"<(system-reminder|t3_context|context|environment_context|user_instructions)\b[^>]*>.*?</\1>", re.S)
COMMAND_NAME = re.compile(r"<command-name>/?([^<]+)</command-name>")


def clean_prompt(text):
    text = SYSTEM_BLOCK.sub("", text or "").strip()
    return text


# Messages that arrive in the user slot but were written by an agent or a tool.
AUTOMATED_PREFIXES = (
    "Delegated task node:", "Act as the ", "[T3 Code:", "Background command completed",
    "Note: the T3 server restarted", "Model preference update", "This replaces a Claude session",
    "Update on pull request #", "Continue where you left off", "[assistant-quote", "You are a subagent",
    "You are reviewing", "You are the ", "<task-notification>", "<subagent", "Warmup", "Context handoff",
)


# Of those, the ones that open a session another agent started.
DELEGATED_PREFIXES = ("Delegated task node:", "Act as the ", "[T3 Code: the agent", "You are a subagent", "Warmup",
                      "You own ")


AUTOMATED_RE = re.compile(
    r"^(\[threads\] |\[[0-9a-f]{6,}[\] ]|You own (one|a|the) |Parent (completed|thread)|Approve #\d+"
    r"|#\d+ (@|stage change)|CORRECTION\b)"
)


def is_automated(text):
    text = text.lstrip()
    return text.startswith(AUTOMATED_PREFIXES) or bool(AUTOMATED_RE.match(text))


def is_injected(text):
    t = text.lstrip()
    return (
        not t
        or t.startswith(("<", "# AGENTS.md", "Caveat:", "Base directory for this skill"))
        or t.startswith("This session is being continued from a previous conversation")
    )


def new_session(sid, agent, host):
    return {
        "id": sid, "agent": agent, "host": host, "kind": "main", "project": "unknown",
        "cwd": None, "branch": None, "title": None, "models": Counter(), "tools": Counter(),
        "shell": Counter(), "git": Counter(), "files": Counter(), "skills": Counter(),
        "commands": Counter(), "tokens": Counter(), "minutes": set(), "prompts": [],
        "interrupts": 0, "start": None, "end": None,
    }


SKILL_CALL = re.compile(r"^[/$]([A-Za-z][A-Za-z0-9:_-]{1,40})\b")


def add_prompt(s, ts, text):
    """Keep a prompt only when a person wrote it."""
    if is_injected(text):
        return
    if is_automated(text):
        if not s["prompts"] and text.lstrip().startswith(DELEGATED_PREFIXES):
            s["kind"] = "delegated"  # the session was started by another agent
        return
    if s["kind"] != "main":
        return
    m = SKILL_CALL.match(text)
    if m:
        s["commands"][m.group(1)] += 1
    s["prompts"].append({"t": ts, "text": text[:PROMPT_CHARS], "len": len(text)})


def touch(s, ts):
    if ts is None:
        return
    s["minutes"].add(int(ts // 60))
    s["start"] = ts if s["start"] is None else min(s["start"], ts)
    s["end"] = ts if s["end"] is None else max(s["end"], ts)


def finish(s, since, until):
    s["minutes"] = sorted(m for m in s["minutes"] if since <= m * 60 < until)
    s["prompts"] = [p for p in s["prompts"] if since <= p["t"] < until] if s["kind"] == "main" else []
    if not s["minutes"] and not s["prompts"]:
        return None
    s["project"] = project_of(s["cwd"]) if s["cwd"] else s["project"]
    for key in ("models", "tools", "shell", "git", "files", "skills", "commands", "tokens"):
        s[key] = dict(s[key])
    return s


def record_tool(s, name, inp):
    s["tools"][name] += 1
    if not isinstance(inp, dict):
        inp = {}
    if name in ("Bash", "exec_command", "shell", "local_shell", "shell_command"):
        cmd = inp.get("command") or inp.get("cmd")
        for prog, sub in shell_programs(cmd):
            s["shell"][prog] += 1
            if sub:
                s["git"][sub] += 1
    elif name in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
        path = inp.get("file_path") or inp.get("notebook_path")
        if path:
            s["files"][path] += 1
    elif name == "Skill":
        if inp.get("skill"):
            s["skills"][str(inp["skill"])] += 1


def record_text_tool(s, text):
    """Codex custom tools (apply_patch, exec) carry free text input."""
    if not isinstance(text, str):
        return
    for path in PATCH_FILE.findall(text):
        s["files"][path.strip()] += 1
    for cmd in EXEC_CMD.findall(text):
        try:
            cmd = json.loads('"' + cmd + '"')
        except Exception:
            pass
        for prog, sub in shell_programs(cmd):
            s["shell"][prog] += 1
            if sub:
                s["git"][sub] += 1
    for nested in EXEC_TOOL.findall(text):
        s["tools"]["exec:" + nested] += 1


# ---------------------------------------------------------------- Claude Code

def scan_claude(args):
    path, host, since, until = args
    sid = os.path.splitext(os.path.basename(path))[0]
    s = new_session(sid, "claude-code", host)
    if "/subagents/" in path:
        s["kind"] = "subagent"
    seen_msgs = set()
    try:
        fh = open(path, encoding="utf-8", errors="replace")
    except OSError as e:
        return {"_error": "%s: %s" % (path, e.strerror or e)}
    with fh:
        for line in fh:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            t = d.get("type")
            if t in ("custom-title", "ai-title", "summary"):
                s["title"] = d.get("customTitle") or d.get("aiTitle") or d.get("title") or d.get("summary") or s["title"]
                continue
            if t not in ("user", "assistant"):
                continue
            ts = parse_ts(d.get("timestamp"))
            if ts is None or ts < since - 86400 or ts >= until + 86400:
                continue
            if d.get("cwd") and not s["cwd"]:
                s["cwd"] = d["cwd"]
            if d.get("gitBranch") and not s["branch"]:
                s["branch"] = d["gitBranch"]
            if d.get("isSidechain"):
                s["kind"] = "subagent"
            msg = d.get("message") or {}
            content = msg.get("content")
            if t == "assistant":
                touch(s, ts)
                mid = msg.get("id")
                if mid and mid not in seen_msgs:
                    seen_msgs.add(mid)
                    model = msg.get("model")
                    if model and not model.startswith("<"):
                        s["models"][model] += 1
                    u = msg.get("usage") or {}
                    s["tokens"]["input"] += u.get("input_tokens") or 0
                    s["tokens"]["output"] += u.get("output_tokens") or 0
                    s["tokens"]["cache_write"] += u.get("cache_creation_input_tokens") or 0
                    s["tokens"]["cache_read"] += u.get("cache_read_input_tokens") or 0
                if isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "tool_use":
                            record_tool(s, block.get("name") or "?", block.get("input"))
                continue
            # user line
            if d.get("isMeta"):
                continue
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                    touch(s, ts)
                    continue
                text = "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
            else:
                continue
            touch(s, ts)
            cmd = COMMAND_NAME.search(text or "")
            if cmd:
                s["commands"][cmd.group(1).strip()] += 1
                continue
            if (text or "").startswith("[Request interrupted"):
                s["interrupts"] += 1
                continue
            add_prompt(s, ts, clean_prompt(text))
    return finish(s, since, until)


# ---------------------------------------------------------------- Codex

TITLES = {}


def _init(titles):
    TITLES.update(titles)


def scan_codex(args):
    path, host, since, until = args
    titles = TITLES
    s = new_session(None, "codex", host)
    fallback_prompts = []
    event_prompts = []
    last_usage = None
    try:
        fh = open(path, encoding="utf-8", errors="replace")
    except OSError as e:
        return {"_error": "%s: %s" % (path, e.strerror or e)}
    with fh:
        for line in fh:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            t = d.get("type")
            p = d.get("payload")
            if not isinstance(p, dict):
                p = {}
            ts = parse_ts(d.get("timestamp"))
            if t == "session_meta":
                s["id"] = p.get("id") or p.get("session_id")
                s["cwd"] = p.get("cwd")
                s["branch"] = (p.get("git") or {}).get("branch")
                src = p.get("source")
                if p.get("originator") == "codex_exec" or src == "exec":
                    s["kind"] = "automated"
                if isinstance(src, dict) and "subagent" in json.dumps(src):
                    s["kind"] = "subagent"
                if p.get("thread_source") == "subagent":
                    s["kind"] = "subagent"
                continue
            if ts is None or ts < since - 86400 or ts >= until + 86400:
                continue
            pt = p.get("type")
            if t == "turn_context":
                if p.get("model"):
                    s["models"][p["model"]] += 1
                if p.get("cwd") and not s["cwd"]:
                    s["cwd"] = p["cwd"]
                continue
            if t == "event_msg":
                if pt == "token_count":
                    info = p.get("info") or {}
                    if info.get("total_token_usage"):
                        last_usage = info["total_token_usage"]
                elif pt == "user_message" and isinstance(p.get("message"), str):
                    event_prompts.append((ts, p["message"]))
                elif pt == "item_completed":
                    item = p.get("item") or {}
                    if item.get("type") == "UserMessage":
                        text = "\n".join(c.get("text", "") for c in item.get("content") or [] if isinstance(c, dict))
                        event_prompts.append((ts, text))
                elif pt == "turn_aborted":
                    s["interrupts"] += 1
                continue
            if t != "response_item":
                continue
            touch(s, ts)
            if pt == "function_call":
                name = p.get("name") or "?"
                try:
                    inp = json.loads(p.get("arguments") or "{}")
                except ValueError:
                    inp = {}
                record_tool(s, name, inp)
            elif pt in ("custom_tool_call", "local_shell_call", "web_search_call"):
                name = p.get("name") or pt.replace("_call", "")
                s["tools"][name] += 1
                if pt == "local_shell_call":
                    for prog, sub in shell_programs((p.get("action") or {}).get("command")):
                        s["shell"][prog] += 1
                        if sub:
                            s["git"][sub] += 1
                record_text_tool(s, p.get("input"))
            elif pt == "message" and p.get("role") == "user":
                text = "\n".join(c.get("text", "") for c in p.get("content") or [] if isinstance(c, dict))
                fallback_prompts.append((ts, text))
    if not s["id"]:
        s["id"] = os.path.basename(path)
    s["title"] = titles.get(s["id"])
    seen = set()
    for ts, text in event_prompts or fallback_prompts:
        text = clean_prompt(text)
        if text in seen:
            continue
        seen.add(text)
        touch(s, ts)
        add_prompt(s, ts, text)
    if last_usage:
        cached = last_usage.get("cached_input_tokens") or 0
        s["tokens"]["input"] = max(0, (last_usage.get("input_tokens") or 0) - cached)
        s["tokens"]["cache_read"] = cached
        s["tokens"]["cache_write"] = last_usage.get("cache_write_input_tokens") or 0
        s["tokens"]["output"] = last_usage.get("output_tokens") or 0
    return finish(s, since, until)


# ---------------------------------------------------------------- prompt history files

def read_history(since, until, claude_dirs, codex_dirs):
    out = []
    for cdir in claude_dirs:
        path = os.path.join(cdir, "history.jsonl")
        if not os.path.exists(path):
            continue
        for line in open(path, encoding="utf-8", errors="replace"):
            try:
                d = json.loads(line)
            except ValueError:
                continue
            ts = parse_ts(d.get("timestamp"))
            text = (d.get("display") or "").strip()
            if ts is None or not (since <= ts < until) or not text:
                continue
            out.append({"t": ts, "text": text[:PROMPT_CHARS], "len": len(text), "agent": "claude-code",
                        "project": project_of(d.get("project")), "session": d.get("sessionId")})
    for xdir in codex_dirs:
        path = os.path.join(xdir, "history.jsonl")
        if not os.path.exists(path):
            continue
        for line in open(path, encoding="utf-8", errors="replace"):
            try:
                d = json.loads(line)
            except ValueError:
                continue
            ts = parse_ts(d.get("ts"))
            text = (d.get("text") or "").strip()
            if ts is None or not (since <= ts < until) or not text:
                continue
            out.append({"t": ts, "text": text[:PROMPT_CHARS], "len": len(text), "agent": "codex",
                        "project": None, "session": d.get("session_id")})
    return out


# ---------------------------------------------------------------- T3 Code

def read_t3(db_path, since, until):
    """T3 Code threads, the messages people typed in them, and linked PRs.

    Prefers the v2 orchestration tables, which record who wrote each message
    (user, agent or system) and which threads an agent started.
    """
    if not os.path.exists(db_path):
        return None
    try:
        con = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=5)
    except sqlite3.Error:
        return None
    con.row_factory = sqlite3.Row
    out = {"threads": [], "messages": [], "prs": [], "agent_texts": []}

    def rows(sql):
        try:
            return con.execute(sql).fetchall()
        except sqlite3.Error:
            return []

    projects = {}
    for r in rows("select project_id, title, workspace_root from projection_projects"):
        root = (r["workspace_root"] or "").rstrip("/")
        projects[r["project_id"]] = r["title"] if not root or root == HOME else project_of(root)

    prs = {}

    def add_pr(thread_id, repo, number, linked, snap):
        ts = parse_ts(linked)
        if ts is None or not (since <= ts < until) or (repo, number) in prs:
            return
        snap = snap or {}
        prs[(repo, number)] = {"thread": thread_id, "repo": repo, "number": number, "t": ts,
                               "state": snap.get("state"), "title": snap.get("title")}

    v2 = rows("select thread_id, payload_json, created_at, updated_at, deleted_at from orchestration_v2_projection_threads")
    if v2:
        for r in v2:
            try:
                p = json.loads(r["payload_json"])
            except ValueError:
                continue
            created, updated = parse_ts(r["created_at"]), parse_ts(r["updated_at"])
            for pr in p.get("pullRequests") or []:
                add_pr(r["thread_id"], pr.get("repository", "?"), pr.get("number"), pr.get("linkedAt"), pr.get("snapshot"))
            if r["deleted_at"] or created is None or not (since <= created < until):
                continue
            lineage = p.get("lineage") or {}
            out["threads"].append({
                "id": r["thread_id"], "title": p.get("title"), "project": projects.get(p.get("projectId"), "unknown"),
                "created": created, "updated": updated, "provider": p.get("providerInstanceId"),
                "model": (p.get("modelSelection") or {}).get("model"), "archived": bool(p.get("archivedAt")),
                "branch": p.get("branch"), "by": p.get("createdBy"),
                "relation": lineage.get("relationshipToParent"), "pinned": bool(p.get("pinnedAt")),
            })
        for r in rows("select thread_id, created_at, payload_json from orchestration_v2_projection_messages where role = 'user'"):
            ts = parse_ts(r["created_at"])
            if ts is None or not (since <= ts < until):
                continue
            try:
                p = json.loads(r["payload_json"])
            except ValueError:
                continue
            text = clean_prompt(p.get("text"))
            if p.get("createdBy") != "user":
                if text:
                    out["agent_texts"].append(re.sub(r"\s+", " ", text.lower()).strip()[:160])
                continue
            if is_injected(text):
                continue
            out["messages"].append({"t": ts, "thread": r["thread_id"], "text": text[:PROMPT_CHARS], "len": len(text)})
    else:
        providers = {r["thread_id"]: r["provider_name"] for r in rows("select thread_id, provider_name from projection_thread_sessions")}
        for r in rows("select * from projection_threads where deleted_at is null"):
            created = parse_ts(r["created_at"])
            if created is None or not (since <= created < until):
                continue
            out["threads"].append({
                "id": r["thread_id"], "title": r["title"], "project": projects.get(r["project_id"], "unknown"),
                "created": created, "updated": parse_ts(r["updated_at"]), "provider": providers.get(r["thread_id"]),
                "model": None, "archived": bool(r["archived_at"]), "branch": r["branch"], "by": None, "relation": None,
                "pinned": False,
            })
        for r in rows("select thread_id, text, created_at from projection_thread_messages where role = 'user'"):
            ts = parse_ts(r["created_at"])
            text = clean_prompt(r["text"])
            if ts is None or not (since <= ts < until) or is_injected(text):
                continue
            out["messages"].append({"t": ts, "thread": r["thread_id"], "text": text[:PROMPT_CHARS], "len": len(text)})
    for r in rows("select thread_id, repository, number, linked_at, snapshot_json from projection_thread_pull_requests"):
        try:
            snap = json.loads(r["snapshot_json"] or "{}")
        except ValueError:
            snap = {}
        add_pr(r["thread_id"], r["repository"], r["number"], r["linked_at"], snap)
    out["prs"] = list(prs.values())
    out["agent_texts"] = sorted(set(out["agent_texts"]))
    con.close()
    return out


# ---------------------------------------------------------------- main

def local_date(text):
    d = datetime.strptime(text, "%Y-%m-%d").astimezone()
    return d.timestamp()


def find_dirs(env, name, markers):
    """Every data directory a tool may have used on this machine, whichever harness runs this:
    ~/.<name>, $<env>, and ~/.<name>-* profiles (people keep one per account)."""
    candidates = [os.path.join(HOME, "." + name)]
    if os.environ.get(env):
        candidates.append(os.path.expanduser(os.environ[env]))
    try:
        candidates += sorted(os.path.join(HOME, n) for n in os.listdir(HOME) if n.startswith("." + name + "-"))
    except OSError:
        pass
    found, seen = [], set()
    for d in candidates:
        real = os.path.realpath(d)
        if real in seen or not os.path.isdir(d):
            continue
        seen.add(real)
        if any(os.path.exists(os.path.join(d, m)) for m in markers):
            found.append(d)
    return found


def list_jsonl(roots, since, errors):
    files = []
    for root in roots:
        if not os.path.isdir(root):
            continue
        for dirpath, _, names in os.walk(root, onerror=lambda e: errors.append("%s: %s" % (e.filename, e.strerror))):
            for n in names:
                if n.endswith(".jsonl"):
                    p = os.path.join(dirpath, n)
                    try:
                        if os.path.getmtime(p) >= since:
                            files.append(p)
                    except OSError as e:
                        errors.append("%s: %s" % (p, e.strerror))
    return files


def probe(label, path, is_dir, files=None, errors=None):
    """found / missing / unreadable, so a sandbox block is reported instead of skipped."""
    info = {"source": label, "path": path, "status": "missing", "files": 0, "error": None}
    if not os.path.exists(path):
        return info
    try:
        if is_dir:
            os.listdir(path)
        else:
            with open(path, "rb") as fh:
                fh.read(1)
        info["status"] = "ok"
    except OSError as e:
        info.update(status="unreadable", error=e.strerror or str(e))
    if files is not None:
        info["files"] = len(files)
    if errors:
        info["status"] = "partial" if info["status"] == "ok" and files else "unreadable"
        info["error"] = "%d unreadable, e.g. %s" % (len(errors), errors[0])
    return info


def main():
    year = datetime.now().year
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", default="%d-01-01" % year, help="first day, YYYY-MM-DD (default: Jan 1 this year)")
    ap.add_argument("--until", default="%d-01-01" % (year + 1), help="day after the last, YYYY-MM-DD")
    ap.add_argument("--host", default=socket.gethostname().split(".")[0])
    ap.add_argument("--claude-dir", action="append",
                    help="Claude Code data dir, repeatable (default: ~/.claude, $CLAUDE_CONFIG_DIR and ~/.claude-*)")
    ap.add_argument("--codex-dir", action="append",
                    help="Codex data dir, repeatable (default: ~/.codex, $CODEX_HOME and ~/.codex-*)")
    ap.add_argument("--t3-db", default=os.path.join(HOME, ".t3", "userdata", "statev2.sqlite"))
    ap.add_argument("--out", help="write here instead of stdout")
    ap.add_argument("--workers", type=int, default=min(8, os.cpu_count() or 2))
    args = ap.parse_args()
    since, until = local_date(args.since), local_date(args.until)
    started = time.time()
    claude_dirs = args.claude_dir or find_dirs("CLAUDE_CONFIG_DIR", "claude", ("projects", "history.jsonl"))
    codex_dirs = args.codex_dir or find_dirs("CODEX_HOME", "codex", ("sessions", "archived_sessions", "history.jsonl"))

    per_dir = {}
    claude_files, codex_files = [], []
    for d in claude_dirs:
        errs = []
        files = list_jsonl([os.path.join(d, "projects")], since, errs)
        per_dir[d] = (files, errs)
        claude_files += files
    for d in codex_dirs:
        errs = []
        files = list_jsonl([os.path.join(d, "sessions"), os.path.join(d, "archived_sessions")], since, errs)
        per_dir[d] = (files, errs)
        codex_files += files

    titles = {}
    for xdir in codex_dirs:
        try:
            for line in open(os.path.join(xdir, "session_index.jsonl"), encoding="utf-8", errors="replace"):
                try:
                    d = json.loads(line)
                    titles[d["id"]] = d.get("thread_name")
                except (ValueError, KeyError):
                    pass
        except OSError:
            pass

    jobs_c = [(p, args.host, since, until) for p in claude_files]
    jobs_x = [(p, args.host, since, until) for p in codex_files]
    # biggest files first so the pool stays busy
    size = lambda j: os.path.getsize(j[0]) if os.path.exists(j[0]) else 0
    jobs_c.sort(key=lambda j: -size(j))
    jobs_x.sort(key=lambda j: -size(j))
    # Worker processes need a real script file; piped over ssh (`python3 -`) runs serially.
    if args.workers > 1 and os.path.isfile(sys.argv[0]):
        with ProcessPoolExecutor(max_workers=args.workers, initializer=_init, initargs=(titles,)) as pool:
            res_c = list(pool.map(scan_claude, jobs_c, chunksize=4))
            res_x = list(pool.map(scan_codex, jobs_x, chunksize=4))
    else:
        _init(titles)
        res_c = [scan_claude(j) for j in jobs_c]
        res_x = [scan_codex(j) for j in jobs_x]
    for job, r in zip(jobs_c + jobs_x, res_c + res_x):
        if r and "_error" in r:
            for d, (files, errs) in per_dir.items():
                if job[0].startswith(d.rstrip("/") + "/"):
                    errs.append(r["_error"])
    # the same session can sit in two profiles (copied or symlinked); keep the fuller copy
    best = {}
    for r in res_c + res_x:
        if not r or "_error" in r:
            continue
        key = (r["agent"], r["id"])
        if key not in best or len(r["minutes"]) > len(best[key]["minutes"]):
            best[key] = r
    sessions = list(best.values())

    retention = None
    for cdir in claude_dirs:
        try:
            value = json.load(open(os.path.join(cdir, "settings.json"))).get("cleanupPeriodDays")
            retention = value if retention is None else max(retention, value or 0)
        except Exception:
            pass
    oldest_claude = min((s["start"] for s in sessions if s["agent"] == "claude-code" and s["start"]), default=None)

    sources = []
    for d in claude_dirs:
        files, errs = per_dir[d]
        sources.append(probe("Claude Code transcripts", os.path.join(d, "projects"), True, files, errs))
        sources.append(probe("Claude Code prompt history", os.path.join(d, "history.jsonl"), False))
    for d in codex_dirs:
        files, errs = per_dir[d]
        sources.append(probe("Codex sessions", os.path.join(d, "sessions"), True, files, errs))
        sources.append(probe("Codex prompt history", os.path.join(d, "history.jsonl"), False))
    if not claude_dirs:
        sources.append(probe("Claude Code", os.path.join(HOME, ".claude"), True))
    if not codex_dirs:
        sources.append(probe("Codex", os.path.join(HOME, ".codex"), True))
    sources.append(probe("T3 Code threads", args.t3_db, False))
    sources = [s for s in sources if s["status"] != "missing" or not s["source"].endswith("prompt history")]
    result = {
        "version": 1, "host": args.host, "home": HOME, "generated_at": time.time(),
        "since": since, "until": until, "user": os.environ.get("USER"),
        "sessions": sessions, "history": read_history(since, until, claude_dirs, codex_dirs),
        "t3": read_t3(args.t3_db, since, until), "sources": sources,
        "notes": {"claude_cleanup_days": retention, "oldest_claude_transcript": oldest_claude,
                  "files_scanned": len(claude_files) + len(codex_files), "seconds": round(time.time() - started, 1)},
    }
    data = json.dumps(result, separators=(",", ":"), default=list)
    if args.out:
        with open(args.out, "w") as fh:
            fh.write(data)
    else:
        sys.stdout.write(data)
    print("%s: %d sessions from %d files in %.0fs%s" % (
        args.host, len(sessions), result["notes"]["files_scanned"], time.time() - started,
        " -> " + args.out if args.out else ""), file=sys.stderr)
    for s in sources:
        detail = "%d files" % s["files"] if s["files"] else ""
        print("  %-28s %-10s %s %s" % (s["source"], s["status"], s["path"],
                                       "(%s)" % (s["error"] or detail) if (s["error"] or detail) else ""), file=sys.stderr)
    if any(s["status"] in ("unreadable", "partial") for s in sources):
        print("WARNING: some sources could not be read, probably a sandbox. Re-run outside the sandbox.", file=sys.stderr)


if __name__ == "__main__":
    main()
