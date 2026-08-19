# introspect

A [Claude Code](https://docs.claude.com/en/docs/claude-code) skill that analyzes the
**current session** end-to-end and writes a self-contained markdown report — with a
top-to-bottom [Mermaid](https://mermaid.js.org/) flow diagram — to an `introspections/`
folder.

## What it captures

Claude Code records each session as a JSONL transcript under
`~/.claude/projects/<slug-of-cwd>/<session-id>.jsonl`. The bundled analyzer parses that
transcript and reconstructs everything the harness orchestrated:

- **Prompts** — every typed user prompt
- **Tool invocations** — chronological spine with per-tool counts
- **Hooks** — every `PreToolUse` / `PostToolUse` / … event the harness ran
- **Sub-agents** — `Agent` / `Task` launches and their sidechain tool activity
- **Skills** — `Skill` invocations
- **External systems** — MCP servers actually called + auth-shaped shell commands
  (gcloud / databricks / aws / gh / Bearer tokens, …)
- **Artifacts** — files written/edited and published Artifacts
- **Session metadata** + a raw record-type census

The generated report opens with a `flowchart TD` diagram: a vertical spine of prompts and
tool calls, an *Artifacts* cluster, and a *Harness orchestration* cluster. File-touching
nodes and artifacts get `click … file://…` hyperlinks. See
[`introspections/`](introspections/) for a sample report.

## Repository layout

```
skills/introspect/
├── SKILL.md            # skill definition + workflow
└── analyze_session.py  # deterministic transcript analyzer (Python 3, stdlib only)
introspections/         # generated reports land here
```

## Make it invocable as a slash command

Claude Code discovers skills in `~/.claude/skills/`. Symlink this skill there and it
becomes available everywhere as **`/introspect`**:

```bash
git clone git@github-vbalasu:vbalasu/introspect.git
ln -s "$(pwd)/introspect/skills/introspect" ~/.claude/skills/introspect
```

Then, in any Claude Code session:

```
/introspect
```

or just ask — "introspect this session" / "what happened in this session". The skill
auto-locates the live transcript for your working directory and writes the report to
`introspections/` in that directory.

> **Note:** The symlink target must be the skill directory (the folder containing
> `SKILL.md`), not the repo root. Restart Claude Code (or run `/skills`) after creating
> the symlink so the skill is picked up.

## Run the analyzer directly

No network access or credentials are required — it only reads local transcript files.

```bash
# Analyze the most recent session for the current working directory
python3 skills/introspect/analyze_session.py

# Analyze a specific transcript, or change the output folder
python3 skills/introspect/analyze_session.py path/to/session.jsonl --out /tmp/reports
```

## Requirements

- Python 3 (standard library only — no dependencies)
- Claude Code (for the slash-command workflow)
