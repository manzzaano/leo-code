<div align="center">

# leo-mcp

**Give your coding agent the real call graph of your repo, with proof,**
**instead of letting it guess by grepping and reading whole files.**

[![Tests](https://github.com/manzzaano/leo-code/actions/workflows/test.yml/badge.svg)](https://github.com/manzzaano/leo-code/actions/workflows/test.yml)
[![Formal Audit](https://github.com/manzzaano/leo-code/actions/workflows/audit.yml/badge.svg)](https://github.com/manzzaano/leo-code/actions/workflows/audit.yml)
[![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue)](pyproject.toml)
[![Protocol](https://img.shields.io/badge/protocol-MCP-6b4fbb)](https://modelcontextprotocol.io)

<table>
<tr>
<td align="center" width="220"><b>100%</b><br/><sub>call-graph precision and recall<br/>vs. Python's own <code>ast</code></sub></td>
<td align="center" width="220"><b>80–97%</b><br/><sub>fewer tokens per lookup<br/>vs. reading the files</sub></td>
<td align="center" width="220"><b>&lt;2 ms</b><br/><sub>slowest graph query<br/>at 271k indexed symbols</sub></td>
</tr>
</table>

</div>

---

## Quickstart

leo-mcp is in beta, published on PyPI and npm:

```bash
uv tool install leo-mcp   # installs the leo-mcp command
leo-mcp doctor                  # checks your setup and prints the config snippet
leo-mcp init --user            # Claude Code: every repo, hooks included, nothing written in them
```

Or in one line, which installs uv if needed and runs `leo-mcp init --user` when Claude Code is there:

```bash
curl -fsSL https://raw.githubusercontent.com/manzzaano/leo-code/main/install.sh | sh                          # macOS / Linux
powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/manzzaano/leo-code/main/install.ps1 | iex"   # Windows
```

Just the server, no hooks: `claude mcp add leo-mcp -- leo-mcp`.

Other clients: run `leo-mcp init --client opencode|cursor|codex` inside your project.

Requirements: [uv](https://docs.astral.sh/uv/), which fetches Python for you. Without uv: `pip install leo-mcp` with Python ≥ 3.11. Or without installing anything: `claude mcp add leo-mcp -- npx -y leo-mcp`. On native Windows `npx` is a batch file and needs a shell: `claude mcp add leo-mcp -- cmd /c npx -y leo-mcp`.
No API key: leo-mcp never calls an LLM. It parses your repo locally.

## Updating

```bash
leo-mcp update
```

One command, however leo-mcp was installed (uv tool, pipx, pip, a venv without pip). It updates in place and works with sessions open. It prints exactly what to do when it can't, for example with an npx/uvx setup. Re-running the one-line installer does the same: it notices leo-mcp is there and calls `leo-mcp update`. (`uv tool install leo-mcp` on its own only says it's already installed.) So "update", "upgrade" or "reinstall" all end in the same place, whoever asks and however they ask. The MCP server tells your agent so.

- **You don't need to watch for releases.** leo-mcp checks PyPI at most once a day, in the background. When there is a newer version, the first answer of each session ends with a line telling the agent to tell you, with the command to run. Only the package name is sent; `LEO_UPDATE_CHECK=0` turns the check off. `leo-mcp update --check` asks right away.
- **Sessions already open keep the old version until you restart them.** A running process can't swap its own code. New sessions use the new version at once.
- **Nothing else to do.** The client config and the hooks point to the same command and the same Python, so they keep working. Old indexes are cleaned up by themselves: other formats right away, unused ones after 60 days, those of folders that no longer exist on the next sweep.
- **On Windows, don't use `uv tool install --force` or `uv tool upgrade` with sessions open.** They rebuild the whole environment while its `python.exe` is in use, fail halfway and leave leo-mcp broken until you reinstall. `leo-mcp update` avoids that. With pip or pipx, Windows can't replace a `leo-mcp.exe` that is running. `leo-mcp update` checks first and, if it's in use, changes nothing and tells you to close those sessions and run it again. With a pip install the command is `python -m leo_code.cli update`, using the Python leo-mcp is installed in; the agent gets the exact line.

## Uninstalling

```bash
leo-mcp init --remove --user   # if you used init --user
leo-mcp init --remove          # in each repo where you ran init
uv tool uninstall leo-mcp      # or: pip uninstall leo-mcp
```

Remove the configuration first: once the package is gone, the hooks left in `settings.json` would fail on every edit. `--remove` only takes out leo-mcp's own hooks and MCP entry and leaves everything else in those files as it was. The index cache (path shown by `leo-mcp doctor`) can then be deleted by hand.

## What your agent gets

Two tools, plus server instructions that tell the agent when to use them.

**`graph`** gives deterministic answers from the parsed call graph, each one cited `file:line`:

```
> graph op=who_calls symbol=get_session
[who_calls] get_session — 10 result(s), with proof:
  · execute_batch (method) @ src/agents/executor_agent.py:32
  · _persist_jobs_sync (function) @ main.py:42
  · analyze_and_report (method) @ src/agents/advisor_agent.py:38
  · jobs (endpoint) @ src/api/app.py:94
  ...
```

| op | answers |
|---|---|
| `where` | where a symbol is defined |
| `who_calls` | its direct callers |
| `impact` | everything that transitively depends on it: what breaks if you change it |
| `trace` | the call path from A to B, including frontend `fetch('/api/x')` → backend route |
| `guard` | `impact` plus which affected symbols have **no test** |

**`get_context`** takes a question in plain language and returns the AST subgraph that answers it: the relevant symbols with their bodies, compressed. Every response says what it saved:

```
[leo-mcp · 1,381 tokens of code context · the 6 source files it draws from are ~7,891 tokens (-82%) · 476 symbols indexed]
```

## CLI

```bash
leo-mcp index        # index the current repo and show what leo-mcp sees
leo-mcp doctor       # check the install, print the config snippet
leo-mcp init         # add leo-mcp to this project's .mcp.json + the pre-edit guard hook
leo-mcp init --no-hook   # ...without the hook
leo-mcp init --user      # Claude Code for all your repos: user-scope server + both hooks, nothing in the repo
leo-mcp init --remove    # undo init in this repo (add --user for the user-wide setup)
```

```
leo-mcp indexed C:\...\NEXUS  (build in 0.17s)
  476 symbols in 35 files
    python           450
    typescript        25
  most depended-on (run graph op=guard before touching these):
    click                             11 callers  src/automation/human_behavior.py:37
    get_session                       10 callers  src/database/db_session.py:26
```

## Languages, and what it doesn't do

- **Full AST:** Python (`ast`) and TypeScript/TSX/JavaScript (tree-sitter), including functions declared as variables or object properties (`const Page = () => …`, `const load = useCallback(() => …)`, `api = { jobs: () => get("/api/jobs") }`) and Python class attributes (`min_match_score: int = 60`).
- **Approximate** (regex-level): Go, Java, Rust, C/C++, C#, Ruby, PHP, Kotlin, Swift and others.
- **Skipped:** dependencies, build output (`node_modules`, `.next`, `dist`, `target`…), minified bundles, files over 512 KB, and anything in `.gitignore` when the repo uses git.
- **Not in the graph:** it is a static graph. Calls through WebSockets, subprocesses, queues, reflection or string-built dispatch are not edges, and using a type (a dataclass in an annotation) is not a call. Values that merely come out of a call (`const rows = items.filter(…)`) are not symbols.
- **Your files stay put.** The index lives in your user cache (`%LOCALAPPDATA%\leo-mcp` or `~/.cache/leo-mcp`), never inside your repo. It is kept up to date incrementally: a filesystem watcher re-parses only what actually changed, so a call that finds nothing new costs nothing (on a 20,000-file tree, re-scanning it cost 1.5-2.0 s per call).

## Configuration

| Env var | Default | Effect |
|---|---|---|
| `LEO_REPO` | client's working dir | repo to index when a tool call gives no `repo_path` |
| `LEO_SEMANTIC` | off | `1` turns on semantic recall in `get_context`; needs the `semantic` extra (`uv tool install "leo-mcp[semantic]"`, sentence-transformers, ~2 GB with torch, ~400 MB more per session). Off even when the extra is installed. `graph` doesn't need it |
| `LEO_IDLE_EXIT_S` | `600` | the index lives in a child process that exits after this many seconds without tool calls, so an idle session gives its memory back (~65 MB left); the next call restarts it from the on-disk index. `0` keeps it |
| `LEO_CALL_TIMEOUT_S` | `900` | a tool call that takes longer stops its worker (the next call starts a fresh one) |
| `LEO_WORKER` | `shared` | `shared`: one process per repo serves every session that queries it, and exits after `LEO_IDLE_EXIT_S` idle or when its last session closes; sessions with different `LEO_*` settings (`LEO_SEMANTIC`, `LEO_MAX_FILE_KB`...) get separate processes. `session`: a child per session. `0`: everything in the server process (memory is kept until the session ends) |
| `LEO_MAX_WALK_FILES` | `50000` | a folder that is not a git repo and has more files than this is not indexed (pass `repo_path` with the project inside it). Nested git repos are never walked into |
| `LEO_SESSION_HINT` | `1` | the SessionStart hook tells the agent how to load and use leo-mcp in a git repo; `0` silences it |
| `LEO_LOG_LEVEL` | `INFO` | the log in `<cache>/logs/leo-code.log`: start-up, indexing with memory, worker start/stop with memory freed, every guard-hook check |
| `LEO_CACHE_DIR` | user cache | where indexes and logs go |
| `LEO_MAX_FILE_KB` | `512` | skip source files larger than this |
| `LEO_WATCH` | `1` | filesystem watcher; `0` falls back to re-scanning the tree (network mounts that drop events) |
| `LEO_GUARD_HOOK` | `1` | the warning before an edit; `0` silences it without touching your settings |
| `LEO_UPDATE_CHECK` | on | `0` stops the daily check for a new version on PyPI (only the package name is sent) |
| `LEO_MCP_FROM` | `leo-mcp==<version>` | source `uvx` uses when the leo-mcp command isn't installed (local wheel, git URL) |


---

## It warns you before your agent breaks something

`leo-mcp init` (and `init --user`) also installs a `PreToolUse` hook in Claude Code. Before the agent edits a
symbol, leo looks up who calls it. If one of its **direct callers** has **no test**, it says
so — to the agent, with each caller as `file:line`, so that it checks them, and to you, in one
line:

```
leo: ensure_structural → 2 direct caller(s) with no test (200+ dependents)
```

The rest of the time it says nothing, by design: a warning that fires on every edit is a
warning you turn off. Callers that *are* covered by a test raise nothing, untested code
further up the chain only counts toward the total, and editing a test file raises nothing.
On leo-code itself it speaks for about 1 symbol in 5 (121 of 565, measured over every symbol).

It costs about 0.3 s per edit on a 1,800-symbol index. It never builds an index (no index yet →
silence), it goes quiet above a 2 MB index (about 13,000 symbols) or past 2 s instead of adding
seconds to every edit, it re-reads the file you are editing if it changed after the index was
written, and it
**never blocks an edit**: it has no way to. It emits no permission decision and always exits
0, and both invariants have tests.

So that "no index yet" doesn't mean a silent first session, `init --user` adds a second hook:
on `SessionStart` in a git repo it starts `leo-mcp index` in the background and returns at
once, printing nothing. Turn it off with `LEO_INDEX_HOOK=0`.

**Its silence is not a guarantee.** Same static graph as the rest of the product: a dependency
through a WebSocket, a queue, a subprocess or a name built from strings is not in it, so the
list can be incomplete. It is a net, not a proof — the decision stays yours.

## The guarantee: structural correctness, proven

`graph` doesn't estimate structure. It walks the parsed graph, and CI checks that graph against parsers that are not leo's. `benchmark/audit_formal.py` re-derives every edge with Python's `ast` and the TypeScript compiler `tsc`, compares edge by edge, and a regression can't merge (`.github/workflows/audit.yml`).

Last green CI run (`FORMAL: 6/6 → IRREFUTABLE`):

| Check | Scale | Measured |
|---|---|---|
| (a) Python graph vs `ast` | leo-code + 3 external repos (~100,400 symbols, ~480,200 edges) | **100.000% precision · 100.000% recall** |
| (a-ts) TS/JS graph vs `tsc` | TypeScript compiler repo (36,739 symbols) | **99.950% precision · 99.926% recall** (31 false / 46 missed of 62.2k edges) |
| (b) guardian coverage vs `coverage.py` | 146 executed functions | **0 false** in either direction |
| (c) blast radius vs real mutation testing | mutated `classify_task`, `get_budget` | every failing test **⊆** predicted |
| (d) latency at scale | 271,493 indexed symbols | worst query **1.98 ms** · guardian **13 ms** |
| (e) post-edit budget | the graph rebuilt after one edit | **≤20 µs/symbol** amortized, and the index is never written inside a tool call |

The TS/JS figure is left unrounded.

## Measured with real agents

**opencode, 15 tasks × 3 runs, full token accounting including subagents** (2026-07-14):

| Metric | Threshold | Result |
|---|---|---|
| Answer quality (LLM judge) | with MCP ≥ without | ✅ +0.18 (5.00 vs 4.82) |
| Duration | ≤ +10% | ✅ −14.2% |
| End-to-end tokens | ≤ +10% median per task | ✅ +1.9% median · **−30.1% pooled** |

The honest claim: savings are per lookup and show up on heavy tasks (pooled −30%). On a typical task the token cost is neutral. What an agent without it can't get is a structurally correct answer. An early "−40% end-to-end" goal was dropped after six configurations measured worse or neutral.

**Field test on a project that isn't this one** (2026-09-15, NEXUS: FastAPI + Next.js/TSX, not a git repo, with 49 MB of saved web pages inside):

| | Result |
|---|---|
| Install from scratch (`uvx`, cold cache) | 6 s, 114 MB, no torch |
| Indexed | 476 symbols (Python 450 · TypeScript 25); 59 of 60 minified bundles skipped |
| Index time | cold 1.0 s · reload from cache 0.05 s (CLI) |
| `graph` latency | < 10 ms |
| `get_context` vs reading the files it covers | −82% and −90% on the two sample questions |
| Files written inside the project | 0 (directory listing diffed before/after) |

Then real agents answered 8 questions about NEXUS whose answers are known, each with and without leo-mcp (read-only, n=1 per question):

| | Claude Code + Sonnet | opencode + DeepSeek V4 Flash |
|---|---|---|
| Tokens, median per task | **−21%** | −4% |
| Tokens, pooled | **−26%** | **−19%** |
| Duration | +0.4% | −2.2% |
| Questions where the agent used leo-mcp | 8/8 | 6/8 |
| Correct answers (without → with) | 7/8 → 7/8 | 7/8 → 7/8 |

Savings came from structural questions (impact of changing a type −59%, "what happens when I press Start" −69%). Simple lookups cost the same or more. With n=1 per question, treat per-task numbers as noisy.

The field test found and fixed several bugs a user would have hit: TS/TSX was never indexed through MCP, two first-use hangs on Windows (a `git` call and a native import, both blocked by the stdio pipe), a Python `d.get()` counted as a caller of a TypeScript `get()`, `who_calls` cited the caller's definition line instead of the call line, and asking about an HTTP endpoint returned its signature without the body.

---

## How it works

```
source ─► AST (Python ast, tree-sitter) ─► capsules: functions/classes with calls, file:line
        ─► per-repo index in the user cache, updated incrementally
        ─► graph: where / who_calls / impact / trace / guard     (no model involved)
        ─► get_context: exact + BM25 + structural scorer (+ semantic, optional) → RRF → compressed
```

Frontend/backend boundary: a `fetch('/api/users')` is stitched to the `@app.get('/api/users')` that serves it (`core/boundary.py`), so `trace` follows data across services. Edges never cross languages by name alone: a Python `d.get()` is not a caller of a TypeScript `get()`.

```
leo_code/
├── cli.py              # leo-mcp serve | index | doctor | init
├── engine.py           # per-repo persistent index + hybrid retrieval + compression
├── core/               # parsers, graphquery (the graph), guardian, boundary
├── rag/                # indexer, compressor, bm25, scorer, optional vector store
└── server/mcp_server.py
npm/                    # npm launcher for a future npm release (runs the Python package via uv)
```

## Development

```bash
git clone https://github.com/manzzaano/leo-code.git && cd leo-code
pip install -e ".[dev]"
pytest -q                               # 279 tests, including an end-to-end stdio server test
node --test npm/bin/leo-mcp.test.js     # launcher
python benchmark/mcp_client_bench.py    # real MCP client, token-reduction gate
```

---

## En español

`leo-mcp` es un servidor MCP que le da a tu agente de código (Claude Code, opencode, Cursor, Codex) el grafo de llamadas real de tu repo. Con él responde dónde se define algo, quién lo llama, qué se rompe si lo cambias y el camino de A a B, citando siempre `archivo:línea`. Sin LLM y sin API key.

Está en beta, publicado en PyPI y npm:

```bash
uv tool install leo-mcp
leo-mcp doctor
claude mcp add leo-mcp -- leo-mcp
```

Para actualizar, siempre `leo-mcp update`, sea cual sea la instalación y aunque haya sesiones abiertas. leo-mcp avisa solo cuando sale una versión nueva: el agente te lo dice. Las sesiones ya abiertas siguen con la versión anterior hasta que las reinicias. Nada más: ni la configuración ni los índices necesitan que hagas nada.

Requisitos: [uv](https://docs.astral.sh/uv/), o Python ≥ 3.11 con `pip install leo-mcp`. El índice vive en la caché de usuario, nunca dentro de tu proyecto. Los números y la metodología están arriba, con los comandos para reproducirlos. El caso de estudio completo está en [leosoftware.dev/sistemas/leo-mcp](https://leosoftware.dev/sistemas/leo-mcp).
