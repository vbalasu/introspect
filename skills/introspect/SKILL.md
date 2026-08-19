---
name: introspect
description: Analyze the current Claude Code session end-to-end — prompts, tool calls, hooks, sub-agents, skills, external systems authenticated into, and outputs — and write a markdown report with a top-to-bottom mermaid flow diagram to introspections/. Triggers on "introspect", "analyze this session", "what happened in this session", "summarize what the agent did", "/introspect".
---

# Introspect the current session

Reconstruct everything that happened in the **current session** and write a
self-contained markdown report — with a top-to-bottom mermaid flow diagram — to
the `introspections/` folder in the current working directory.

The session lives in a JSONL transcript that the harness writes to
`~/.claude/projects/<slug-of-cwd>/<session-id>.jsonl`. A bundled analyzer script
parses that transcript and generates the report deterministically, so run it
rather than trying to reconstruct the session from memory (memory is lossy and
misses hooks, sidechains, and loaded context).

## Steps

1. **Run the analyzer** from the current working directory:

   ```bash
   python3 "$CLAUDE_PLUGIN_ROOT/analyze_session.py"
   ```

   If `$CLAUDE_PLUGIN_ROOT` is not set, use the skill's own directory — the
   script sits next to this SKILL.md (e.g.
   `~/.claude/skills/introspect/analyze_session.py`).

   The script auto-locates the live session transcript (most-recently-modified
   JSONL for this cwd), extracts everything below, and writes
   `introspections/<timestamp>-<title>.md`. It prints the report path plus a
   one-line census on stdout.

   It captures:
   - **Prompts** — every typed user prompt.
   - **Tool invocations** — chronological spine with per-tool counts.
   - **Hooks** — every `PreToolUse` / `PostToolUse` / etc. event the harness ran.
   - **Sub-agents** — `Agent`/`Task` launches and sidechain tool activity.
   - **Skills** — `Skill` invocations.
   - **External systems** — MCP servers actually called, and auth-shaped shell
     commands (gcloud / databricks / aws / gh / Bearer tokens, …).
   - **Artifacts** — files written/edited and published Artifacts.
   - **Session metadata** + a raw record-type census.

   The mermaid diagram is `flowchart TD` (top→bottom): a vertical spine of
   prompts and tool calls, an *Artifacts* cluster, and a *Harness orchestration*
   cluster (hooks, sub-agents, skills). File-touching nodes and artifacts get
   `click … file://…` hyperlinks; prompt nodes link to the report's Prompts
   section.

2. **Read the generated report** and sanity-check it — especially that the
   mermaid block is well-formed (balanced ``` fences, no stray quotes/brackets
   in labels). Fix any diagram syntax issues in place with Edit if needed.

3. **Enrich (optional but preferred):** add a short prose **"What happened"**
   summary near the top (2–5 sentences) capturing the session's intent and
   outcome — the one thing the mechanical extraction can't infer. Keep
   everything the script produced.

4. **Report back** to the user with the report path and a 1–2 line summary
   (prompt/tool/hook/artifact counts). Offer to open it.

## Notes

- Pass an explicit transcript path as the first argument to analyze a specific
  session; use `--out DIR` to change the output folder.
- The report can't include the records written *after* it is generated (its own
  final write); that's expected — note the report path rather than expecting it
  to appear in its own artifact list.
- No network access or credentials are needed; it only reads local transcript
  files under `~/.claude/projects/`.
