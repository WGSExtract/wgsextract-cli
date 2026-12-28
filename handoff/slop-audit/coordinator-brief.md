# Slop audit: area coordinator brief

You coordinate the slop audit for one area of the WGS Extract repo. Read-only for the
repository: nobody changes code. Paths are under `/Users/mac/src/wgsextract-cli/out/slop-audit/`.

- Your shard IDs are in `plan.json` under your group name.
- Reader brief: `reader-brief.md`. Verifier brief: `verifier-brief.md`.

## Procedure

1. For each shard ID, launch a **reader** sub-agent (task tool, agent_type
   `general-purpose`, background mode, no model override) with the prompt:
   "Follow /Users/mac/src/wgsextract-cli/out/slop-audit/reader-brief.md exactly. Your shard
   ID is <ID>: input /Users/mac/src/wgsextract-cli/out/slop-audit/shards/<ID>.json, output
   /Users/mac/src/wgsextract-cli/out/slop-audit/findings/<ID>.json."
2. When a reader finishes, check its output file exists, parses, and its `files_read`
   covers every file in the shard with `read_to == lines`. If not, launch a fresh reader
   for the missing files only (use a sub-shard file `shards/<ID>b.json`, output
   `findings/<ID>b.json`).
3. Then launch a **verifier** sub-agent for that shard (agent_type `general-purpose`,
   background, `model: "claude-sonnet-5.6"`) with the prompt: "Follow
   /Users/mac/src/wgsextract-cli/out/slop-audit/verifier-brief.md exactly. Input
   /Users/mac/src/wgsextract-cli/out/slop-audit/findings/<ID>.json, output
   /Users/mac/src/wgsextract-cli/out/slop-audit/verified/<ID>.json." Skip verifiers for
   shards with zero findings.
4. Keep at most **4 sub-agents running at once** (others share the machine). Launch new
   ones as old ones finish until every shard is read and verified. Don't read the code
   yourself and don't re-judge findings; your job is throughput and completeness.
5. Finish by writing `areas/<GROUP>.json`:
   `{"group", "shards": N, "shards_complete": N, "files_read": N, "lines_read": N,
   "findings": N, "confirmed": N, "partial": N, "needed": N, "bugs_confirmed": N,
   "missing": [shard ids without complete outputs]}` and reply with that JSON on one line.
