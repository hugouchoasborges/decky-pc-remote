# PC Remote — project notes

## AI memory (Harness)

AI context and memories for this repo live in **Hugo's Library**, space **Harness › PC Remote (decky-pc-remote)**
(key `github.com/hugouchoasborges/decky-pc-remote`).

- **Claude Code on Hugo's PC:** injected automatically at session start.
- **Other agents / no block:** `node ~/.claude/skills/hugo-library/scripts/harness.mjs context --cwd <this repo>`.
- **New memory** → save it to the Harness without asking (`harness.mjs add ...`).
