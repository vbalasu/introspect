#!/usr/bin/env python3
"""
introspect — analyze the current Claude Code session transcript and write a
markdown report (with a top-to-bottom mermaid flow diagram) to introspections/.

Reads the session JSONL that Claude Code writes to
  ~/.claude/projects/<slug-of-cwd>/<session-id>.jsonl
and reconstructs everything the harness orchestrated:

  * user prompts (typed)
  * assistant tool invocations (chronological spine)
  * hooks that fired (PreToolUse / PostToolUse / etc.)
  * sub-agents launched (Agent / Task) and their sidechain activity
  * skills invoked (Skill tool)
  * external systems touched (MCP servers + auth-shaped shell commands)
  * artifacts / files produced (Write / Edit / NotebookEdit / Artifact)
  * session metadata + a raw record-type census

Usage:
    python3 analyze_session.py [TRANSCRIPT.jsonl] [--out DIR]

With no transcript argument it auto-locates the most-recently-modified JSONL
for the current working directory (falling back to a global scan).
"""

import json
import os
import re
import sys
import glob
from datetime import datetime

# ----------------------------------------------------------------------------
# Locating the transcript
# ----------------------------------------------------------------------------

def slugify_cwd(path):
    """Claude Code turns a cwd into a project folder name by replacing every
    non-alphanumeric character with a dash (leading slash -> leading dash)."""
    return re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(path))


def find_transcript(explicit=None):
    if explicit:
        if not os.path.isfile(explicit):
            sys.exit(f"[introspect] transcript not found: {explicit}")
        return explicit

    projects = os.path.expanduser("~/.claude/projects")
    candidates = []

    slug_dir = os.path.join(projects, slugify_cwd(os.getcwd()))
    if os.path.isdir(slug_dir):
        candidates = glob.glob(os.path.join(slug_dir, "*.jsonl"))

    if not candidates:  # fall back to a global scan across all projects
        candidates = glob.glob(os.path.join(projects, "*", "*.jsonl"))

    if not candidates:
        sys.exit(f"[introspect] no session transcript found under {projects}")

    # The live session's file is the one being appended to right now.
    return max(candidates, key=os.path.getmtime)


# ----------------------------------------------------------------------------
# Parsing helpers
# ----------------------------------------------------------------------------

def load(path):
    records = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


def ts_of(rec):
    return rec.get("timestamp") or ""


def fmt_ts(ts):
    if not ts:
        return "?"
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ts


def duration(start, end):
    try:
        a = datetime.fromisoformat(start.replace("Z", "+00:00"))
        b = datetime.fromisoformat(end.replace("Z", "+00:00"))
        secs = int((b - a).total_seconds())
    except Exception:
        return "?"
    if secs < 60:
        return f"{secs}s"
    m, s = divmod(secs, 60)
    if m < 60:
        return f"{m}m {s}s"
    h, m = divmod(m, 60)
    return f"{h}h {m}m"


# text sanitiser for mermaid node labels
def mlabel(text, limit=60):
    text = re.sub(r"\s+", " ", str(text)).strip()
    text = re.sub(r"[^A-Za-z0-9 .,:_/@=+\-]", " ", text)  # drop quotes/brackets/etc
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text or "(empty)"


def mcp_server(name):
    # mcp__<server>__<method>  -> (server, method)
    m = re.match(r"^mcp__([^_].*?)__(.+)$", name)
    if m:
        return m.group(1), m.group(2)
    return None, None


AUTH_PATTERNS = [
    (r"gcloud\s+auth", "gcloud (Google Cloud)"),
    (r"databricks\s+(auth|configure)", "Databricks CLI auth"),
    (r"databricks\s+.*--profile\s+(\S+)", "Databricks profile"),
    (r"aws\s+(sso\s+login|configure|.*login)", "AWS CLI"),
    (r"\bsf\s+org\s+login|sfdx\s+force:auth", "Salesforce CLI"),
    (r"gh\s+auth\s+login", "GitHub CLI auth"),
    (r"\baz\s+login", "Azure CLI"),
    (r"docker\s+login", "Docker registry"),
    (r"kubectl\s+config", "Kubernetes"),
    (r"Authorization:\s*Bearer", "Bearer-token HTTP call"),
    (r"(oauth|access[_-]?token|refresh[_-]?token)", "OAuth / token exchange"),
]


def short_tool_desc(name, inp):
    inp = inp or {}
    if name == "Bash":
        return inp.get("description") or inp.get("command", "")
    if name in ("Read", "Write", "Edit", "NotebookEdit"):
        p = inp.get("file_path") or inp.get("notebook_path") or ""
        return os.path.basename(p) or p
    if name == "Skill":
        s = inp.get("skill", "")
        return f"{s} {inp.get('args','')}".strip()
    if name in ("Agent", "Task"):
        return f"{inp.get('subagent_type','agent')}: {inp.get('description','')}".strip(": ")
    if name == "Artifact":
        return inp.get("title") or inp.get("file_path") or inp.get("action", "publish")
    if name in ("Grep", "Glob"):
        return inp.get("pattern", "")
    if name.startswith("mcp__"):
        server, method = mcp_server(name)
        return f"{server}/{method}"
    # generic: first string value
    for v in inp.values():
        if isinstance(v, str) and v:
            return v
    return name


def category(name):
    if name.startswith("mcp__"):
        return "mcp"
    if name == "Skill":
        return "skill"
    if name in ("Agent", "Task"):
        return "agent"
    if name in ("Write", "Edit", "NotebookEdit", "Artifact"):
        return "output"
    return "tool"


# ----------------------------------------------------------------------------
# Core extraction
# ----------------------------------------------------------------------------

def analyze(records):
    meta = {
        "sessionId": None, "cwd": None, "gitBranch": None, "version": None,
        "model": None, "entrypoint": None, "origin": None,
        "permissionMode": None, "mode": None, "aiTitle": None,
    }
    type_census = {}
    prompts = []          # {text, ts, source}
    spine = []            # ordered: {"kind": "prompt"|"tool", ...}
    tool_calls = []       # {id, name, input, ts, category, desc}
    tools_by_id = {}
    hooks = []            # {event, name, toolUseID, ts}
    sidechain_tools = []  # tool_use inside sub-agents
    tokens_last = None
    ctx = {"deferred_tools": 0, "agent_types": 0, "mcp_servers": [], "skills_listed": 0}

    cur_prompt = -1

    for rec in records:
        t = rec.get("type", "?")
        type_census[t] = type_census.get(t, 0) + 1
        for k in ("sessionId", "cwd", "gitBranch", "version", "entrypoint",
                  "origin", "permissionMode"):
            if not meta.get(k) and rec.get(k):
                meta[k] = rec.get(k)

        if t == "mode" and not meta["mode"]:
            meta["mode"] = rec.get("mode")
        elif t == "permission-mode" and not meta["permissionMode"]:
            meta["permissionMode"] = rec.get("permissionMode")
        elif t == "ai-title":
            meta["aiTitle"] = rec.get("aiTitle") or meta["aiTitle"]

        elif t == "assistant":
            msg = rec.get("message", {})
            if not meta["model"] and msg.get("model"):
                meta["model"] = msg.get("model")
            side = rec.get("isSidechain")
            for block in msg.get("content", []) or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use":
                    name = block.get("name", "?")
                    inp = block.get("input", {}) or {}
                    entry = {
                        "id": block.get("id"),
                        "name": name,
                        "input": inp,
                        "ts": ts_of(rec),
                        "category": category(name),
                        "desc": short_tool_desc(name, inp),
                    }
                    if side:
                        sidechain_tools.append(entry)
                    else:
                        tool_calls.append(entry)
                        tools_by_id[entry["id"]] = entry
                        spine.append({"kind": "tool", **entry})

        elif t == "user":
            msg = rec.get("message", {})
            content = msg.get("content")
            if isinstance(content, str) and rec.get("promptSource") == "typed" \
                    and not rec.get("isSidechain"):
                cur_prompt += 1
                p = {"text": content, "ts": ts_of(rec), "index": cur_prompt}
                prompts.append(p)
                spine.append({"kind": "prompt", **p})

        elif t == "attachment":
            att = rec.get("attachment", {}) or {}
            atype = att.get("type")
            if atype == "hook_success":
                hooks.append({
                    "event": att.get("hookEvent") or "",
                    "name": att.get("hookName") or "",
                    "toolUseID": att.get("toolUseID"),
                    "ts": ts_of(rec),
                })
            elif atype == "total_tokens_reminder":
                tokens_last = att.get("text", "")
            elif atype == "deferred_tools_delta":
                ctx["deferred_tools"] += len(att.get("addedNames", []) or [])
            elif atype == "agent_listing_delta":
                ctx["agent_types"] += len(att.get("addedTypes", []) or [])
            elif atype == "mcp_instructions_delta":
                ctx["mcp_servers"] += att.get("addedNames", []) or []
            elif atype == "skill_listing":
                ctx["skills_listed"] += att.get("content", "").count("\n- ") + 1

    # external systems: MCP servers actually called + auth-shaped bash commands
    mcp_used = {}
    auth_hits = {}
    for tc in tool_calls + sidechain_tools:
        if tc["name"].startswith("mcp__"):
            srv, method = mcp_server(tc["name"])
            mcp_used.setdefault(srv, set()).add(method)
        if tc["name"] == "Bash":
            cmd = tc["input"].get("command", "")
            for pat, label in AUTH_PATTERNS:
                if re.search(pat, cmd, re.IGNORECASE):
                    auth_hits.setdefault(label, set()).add(cmd[:120])

    # artifacts produced
    artifacts = []
    seen_files = set()
    for tc in tool_calls:
        if tc["name"] in ("Write", "Edit", "NotebookEdit"):
            fp = tc["input"].get("file_path") or tc["input"].get("notebook_path")
            if fp and fp not in seen_files:
                seen_files.add(fp)
                artifacts.append({"path": fp, "via": tc["name"]})
        elif tc["name"] == "Artifact":
            artifacts.append({"path": tc["input"].get("file_path", "(published artifact)"),
                              "via": "Artifact"})

    # skills + sub-agents
    skills = [tc for tc in tool_calls if tc["name"] == "Skill"]
    subagents = [tc for tc in tool_calls if tc["name"] in ("Agent", "Task")]

    # per-tool counts
    counts = {}
    for tc in tool_calls:
        counts[tc["name"]] = counts.get(tc["name"], 0) + 1

    # hook aggregation by event:name
    hook_agg = {}
    for h in hooks:
        key = f"{h['event'] or h['name']}"
        hook_agg[key] = hook_agg.get(key, 0) + 1

    times = [ts_of(r) for r in records if ts_of(r)]
    start = min(times) if times else ""
    end = max(times) if times else ""

    return {
        "meta": meta, "census": type_census, "prompts": prompts, "spine": spine,
        "tool_calls": tool_calls, "counts": counts, "hooks": hooks,
        "hook_agg": hook_agg, "sidechain_tools": sidechain_tools,
        "mcp_used": mcp_used, "auth_hits": auth_hits, "artifacts": artifacts,
        "skills": skills, "subagents": subagents, "tokens_last": tokens_last,
        "ctx": ctx, "start": start, "end": end,
        "tools_by_id": tools_by_id,
    }


# ----------------------------------------------------------------------------
# Mermaid diagram (top-to-bottom)
# ----------------------------------------------------------------------------

CLASSDEFS = """    classDef prompt fill:#1f6feb,stroke:#0b3d91,color:#fff;
    classDef tool fill:#eef2f7,stroke:#8a94a6,color:#1b1f24;
    classDef mcp fill:#7b3ff2,stroke:#4b1fa8,color:#fff;
    classDef agent fill:#d97706,stroke:#92400e,color:#fff;
    classDef skill fill:#059669,stroke:#065f46,color:#fff;
    classDef output fill:#0891b2,stroke:#0e4f5c,color:#fff;
    classDef harness fill:#fde68a,stroke:#b45309,color:#3a2a00;
    classDef start fill:#111827,stroke:#000,color:#fff;"""


def build_mermaid(a):
    meta = a["meta"]
    lines = ["```mermaid", "flowchart TD", CLASSDEFS]
    clicks = []
    nid = 0

    def new_id():
        nonlocal nid
        nid += 1
        return f"n{nid}"

    start_id = "start0"
    lines.append(f'    {start_id}(["Session start · {mlabel(meta.get("model") or "?", 30)}"]):::start')

    prev = start_id
    prompt_no = 0
    for ev in a["spine"]:
        node = new_id()
        if ev["kind"] == "prompt":
            prompt_no += 1
            label = f"Prompt {prompt_no}: {mlabel(ev['text'], 70)}"
            lines.append(f'    {node}["{label}"]:::prompt')
            clicks.append(f'    click {node} "#prompts" "Jump to prompts"')
        else:  # tool
            cat = ev["category"]
            label = f"{ev['name']}: {mlabel(ev['desc'], 46)}"
            shape_l, shape_r = ("[", "]")
            if cat == "agent":
                shape_l, shape_r = ("[[", "]]")
            elif cat == "output":
                shape_l, shape_r = ("[/", "/]")
            lines.append(f'    {node}{shape_l}"{label}"{shape_r}:::{cat}')
            # hyperlink file-touching tools to the file
            fp = ev["input"].get("file_path") or ev["input"].get("notebook_path")
            if fp:
                clicks.append(f'    click {node} "file://{fp}" "Open {os.path.basename(fp)}"')
        lines.append(f"    {prev} --> {node}")
        prev = node

    # Outputs cluster
    if a["artifacts"]:
        out_hdr = new_id()
        lines.append(f'    {out_hdr}[/"Outputs · {len(a["artifacts"])} file(s)"/]:::output')
        lines.append(f"    {prev} --> {out_hdr}")
        lines.append('    subgraph OUTPUTS["Artifacts produced"]')
        lines.append("        direction TB")
        for art in a["artifacts"]:
            fnode = new_id()
            lines.append(f'        {fnode}["{mlabel(os.path.basename(art["path"]) or art["path"], 44)} ({art["via"]})"]:::output')
            clicks.append(f'    click {fnode} "file://{art["path"]}" "Open file"')
        lines.append("    end")
        lines.append(f"    {out_hdr} --> OUTPUTS")

    # Harness orchestration cluster (hooks, sub-agents, skills, loaded context)
    lines.append('    subgraph HARNESS["Harness orchestration"]')
    lines.append("        direction TB")
    any_harness = False
    for key, n in sorted(a["hook_agg"].items()):
        hn = new_id()
        lines.append(f'        {hn}[/"hook · {mlabel(key,30)} ×{n}"/]:::harness')
        any_harness = True
    for sa in a["subagents"]:
        hn = new_id()
        lines.append(f'        {hn}[["sub-agent · {mlabel(sa["desc"],34)}"]]:::agent')
        any_harness = True
    for sk in a["skills"]:
        hn = new_id()
        lines.append(f'        {hn}["skill · {mlabel(sk["desc"],34)}"]:::skill')
        any_harness = True
    if a["sidechain_tools"]:
        hn = new_id()
        lines.append(f'        {hn}["sub-agent internals · {len(a["sidechain_tools"])} tool call(s)"]:::agent')
        any_harness = True
    if not any_harness:
        hn = new_id()
        lines.append(f'        {hn}["(no hooks / sub-agents / skills)"]:::harness')
    lines.append("    end")
    lines.append(f"    {start_id} -.-> HARNESS")

    lines.extend(clicks)
    lines.append("```")
    return "\n".join(lines)


# ----------------------------------------------------------------------------
# Markdown report
# ----------------------------------------------------------------------------

def build_report(a, transcript_path):
    meta = a["meta"]
    now = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    title = meta.get("aiTitle") or "Session"
    out = []
    out.append(f"# Session Introspection — {title}")
    out.append("")
    out.append(f"> Generated {now}")
    out.append(f"> · Session `{meta.get('sessionId','?')}`"
               f" · Model `{meta.get('model','?')}`"
               f" · Claude Code `{meta.get('version','?')}`")
    out.append(f"> · Transcript: [`{os.path.basename(transcript_path)}`](file://{transcript_path})")
    out.append("")

    # Overview
    out.append("## Overview")
    out.append("")
    out.append("| | |")
    out.append("|---|---|")
    out.append(f"| Working directory | `{meta.get('cwd','?')}` |")
    out.append(f"| Git branch | `{meta.get('gitBranch') or '(none)'}` |")
    out.append(f"| Entry point | `{meta.get('entrypoint') or '?'}` |")
    out.append(f"| Mode / permission | `{meta.get('mode') or '?'}` / `{meta.get('permissionMode') or '?'}` |")
    out.append(f"| Started | {fmt_ts(a['start'])} |")
    out.append(f"| Ended (last record) | {fmt_ts(a['end'])} |")
    out.append(f"| Duration | {duration(a['start'], a['end'])} |")
    out.append(f"| Prompts (typed) | {len(a['prompts'])} |")
    out.append(f"| Tool calls | {len(a['tool_calls'])} |")
    out.append(f"| Hook events | {len(a['hooks'])} |")
    out.append(f"| Sub-agents launched | {len(a['subagents'])} |")
    out.append(f"| Skills invoked | {len(a['skills'])} |")
    out.append(f"| MCP servers touched | {len(a['mcp_used'])} |")
    out.append(f"| Artifacts produced | {len(a['artifacts'])} |")
    if a["tokens_last"]:
        tok = re.sub(r"</?total_tokens>", "", a["tokens_last"]).strip()
        out.append(f"| Token budget (last seen) | {tok} |")
    out.append("")

    # Flow diagram
    out.append("## Flow diagram")
    out.append("")
    out.append(build_mermaid(a))
    out.append("")

    # Prompts
    out.append('<a id="prompts"></a>')
    out.append("## Prompts")
    out.append("")
    if not a["prompts"]:
        out.append("_No typed prompts recorded._")
    for p in a["prompts"]:
        text = p["text"].strip()
        first = text.splitlines()[0]
        out.append(f"**{p['index']+1}. [{fmt_ts(p['ts'])}]** {first}")
        rest = "\n".join(text.splitlines()[1:]).strip()
        if rest:
            out.append("")
            out.append("<details><summary>full prompt</summary>")
            out.append("")
            out.append("```text")
            out.append(text)
            out.append("```")
            out.append("</details>")
        out.append("")

    # Tool invocations
    out.append("## Tool invocations")
    out.append("")
    if a["counts"]:
        out.append("| Tool | Calls |")
        out.append("|---|---:|")
        for name, c in sorted(a["counts"].items(), key=lambda kv: (-kv[1], kv[0])):
            out.append(f"| `{name}` | {c} |")
        out.append("")
        out.append("<details><summary>chronological tool call detail</summary>")
        out.append("")
        for i, tc in enumerate(a["tool_calls"], 1):
            out.append(f"{i}. `{tc['name']}` — {mlabel(tc['desc'], 100)}  \n   _{fmt_ts(tc['ts'])}_")
        out.append("")
        out.append("</details>")
    else:
        out.append("_No tool calls recorded._")
    out.append("")

    # External systems & authentication
    out.append("## External systems & authentication")
    out.append("")
    if a["mcp_used"]:
        out.append("**MCP servers accessed:**")
        out.append("")
        for srv, methods in sorted(a["mcp_used"].items()):
            out.append(f"- `{srv}` — {', '.join(sorted(m for m in methods if m))}")
        out.append("")
    if a["auth_hits"]:
        out.append("**Authentication / credentialed commands detected:**")
        out.append("")
        for label, cmds in sorted(a["auth_hits"].items()):
            out.append(f"- **{label}**")
            for c in sorted(cmds):
                out.append(f"    - `{mlabel(c, 100)}`")
        out.append("")
    if not a["mcp_used"] and not a["auth_hits"]:
        out.append("_No MCP calls or auth-shaped commands detected in this session._")
    out.append("")

    # Harness orchestration
    out.append("## Harness orchestration")
    out.append("")
    out.append("### Hooks fired")
    if a["hooks"]:
        out.append("")
        out.append("| Event / hook | Count |")
        out.append("|---|---:|")
        for key, n in sorted(a["hook_agg"].items()):
            out.append(f"| `{key}` | {n} |")
    else:
        out.append("")
        out.append("_No hooks fired._")
    out.append("")
    out.append("### Sub-agents")
    if a["subagents"]:
        out.append("")
        for sa in a["subagents"]:
            inp = sa["input"]
            out.append(f"- **{inp.get('subagent_type','agent')}** — {inp.get('description','')}")
    else:
        out.append("")
        out.append("_No sub-agents launched._")
    if a["sidechain_tools"]:
        out.append("")
        out.append(f"_Sidechain (sub-agent) tool activity: {len(a['sidechain_tools'])} call(s)._")
    out.append("")
    out.append("### Skills invoked")
    if a["skills"]:
        out.append("")
        for sk in a["skills"]:
            out.append(f"- `{sk['input'].get('skill','?')}` {sk['input'].get('args','')}".rstrip())
    else:
        out.append("")
        out.append("_No skills invoked._")
    out.append("")
    out.append("### Context loaded at session start")
    out.append("")
    ctx = a["ctx"]
    out.append(f"- Deferred tools registered: {ctx['deferred_tools']}")
    out.append(f"- Sub-agent types available: {ctx['agent_types']}")
    out.append(f"- MCP servers with instructions: {len(ctx['mcp_servers'])}"
               + (f" ({', '.join(ctx['mcp_servers'])})" if ctx['mcp_servers'] else ""))
    out.append(f"- Skills listed as available: ~{ctx['skills_listed']}")
    out.append("")

    # Artifacts
    out.append("## Artifacts & outputs")
    out.append("")
    if a["artifacts"]:
        for art in a["artifacts"]:
            out.append(f"- [`{art['path']}`](file://{art['path']}) — via `{art['via']}`")
    else:
        out.append("_No files written or edited._")
    out.append("")

    # Raw census
    out.append("## Raw record census")
    out.append("")
    out.append("| Record type | Count |")
    out.append("|---|---:|")
    for t, c in sorted(a["census"].items(), key=lambda kv: (-kv[1], kv[0])):
        out.append(f"| `{t}` | {c} |")
    out.append("")
    out.append("---")
    out.append("")
    out.append("_Generated by the `introspect` skill._")
    out.append("")
    return "\n".join(out)


# ----------------------------------------------------------------------------
# main
# ----------------------------------------------------------------------------

def main():
    args = sys.argv[1:]
    out_dir = os.path.join(os.getcwd(), "introspections")
    explicit = None
    i = 0
    while i < len(args):
        if args[i] == "--out":
            out_dir = args[i + 1]
            i += 2
        else:
            explicit = args[i]
            i += 1

    transcript = find_transcript(explicit)
    records = load(transcript)
    a = analyze(records)

    os.makedirs(out_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    title_slug = re.sub(r"[^a-z0-9]+", "-",
                        (a["meta"].get("aiTitle") or "session").lower()).strip("-") or "session"
    out_path = os.path.join(out_dir, f"{stamp}-{title_slug}.md")

    report = build_report(a, transcript)
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(report)

    print(f"[introspect] transcript : {transcript}")
    print(f"[introspect] records     : {len(records)}")
    print(f"[introspect] prompts={len(a['prompts'])} tools={len(a['tool_calls'])} "
          f"hooks={len(a['hooks'])} subagents={len(a['subagents'])} "
          f"skills={len(a['skills'])} mcp={len(a['mcp_used'])} "
          f"artifacts={len(a['artifacts'])}")
    print(f"[introspect] report      : {out_path}")


if __name__ == "__main__":
    main()
