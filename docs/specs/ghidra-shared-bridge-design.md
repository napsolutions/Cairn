# Design sketch: Ghidra across many samples (the "shared bridge")

> Status: **increment 1 implemented**; the rest is RFC. This lifts the "one
> binary per dispatcher run" limitation called out in
> [`../guides/malware-re-static-analysis.md`](../guides/malware-re-static-analysis.md).
>
> **Decided:** the sample reference is a **generic per-project `mcp_vars` map**
> (open question 1), not a Ghidra-specific field — it future-proofs other MCP
> servers. **Shipped (A, per-project sample binding):** projects carry `mcp_vars`
> (server), `mcp_servers` values take `{name}` placeholders resolved per project
> (plus the `project_id` builtin), resolution fails closed on a missing value.
> **Shipped (B1, warm persistence for the single-worker case):** a
> `{project_scratch_dir}` builtin gives each project a stable, container-local
> directory across its task execs, so Ghidra's `--project` database is written
> once and reused. Because Ghidra locks a project, this requires
> `max_project_workers: 1` while a warm dir is shared (see Concurrency).
> **Still RFC:** concurrent-warm analysis (B2, a long-lived in-container Ghidra
> server over the `url` transport) and the standalone service (C).

## Goal

Run **one dispatcher over many samples**, each as its own Cairn project, with
Ghidra available to the analyst for every sample — without re-paying Ghidra's
expensive auto-analysis on every task, and without one sample's analysis leaking
into another's.

## What actually blocks this today (grounded in the code)

The shipped integration (PR #8) wires GhidraMCP as a **stdio** MCP server launched
from static `worker.mcp_servers` config:

```yaml
mcp_servers:
  ghidra:
    command: "ghidra-mcp"
    args: ["--headless", "--extension-jar", "/opt/ghidramcp/GhidraMCP.jar",
           "--binary", "/samples/REPLACE_WITH_SAMPLE"]
```

Two distinct problems hide inside "one binary per run":

1. **The sample path is static config, shared by every project.** Cairn already
   runs **one container per project** (`ContainerManager.container_name` →
   `cairn-dispatch-<project_id>`, `ensure_running(project.project.id)`), and the
   task layer already holds the `Project` when it launches the agent
   (`run_explore_task` has `project` in scope at the `driver.build_execute(...)`
   call). But `mcp_config_argv(worker)` reads **worker config only** — there is no
   per-project value to put in `--binary`. So every project would point Ghidra at
   the same file.

2. **Analysis is re-run on every task.** Each task is a fresh `claude -p` exec
   (`build_exec_process`), which spawns a **new** stdio GhidraMCP subprocess, which
   re-imports and re-auto-analyzes the sample. Real samples take minutes to
   analyze; a project runs many `explore`/`verify` tasks. Paying full analysis per
   task is the real cost, and it is what a "bridge" (a warm, persistent Ghidra)
   actually buys us — not multi-sample-in-one-Ghidra.

So "shared bridge" decomposes into two separable features: **(A) per-project
sample binding** and **(B) warm, persistent per-project analysis**.

## Non-goal / anti-pattern: one Ghidra holding every sample

The literal reading — a single Ghidra process with every sample imported as a
program, switched per request — is tempting but wrong for malware:

- GhidraMCP tools act on the **current program**; multi-program switching under
  concurrent analysts is racy and easy to get wrong (analyst A's decompile lands
  on analyst B's program).
- It collapses the per-project **isolation** Cairn gives us for free. Cross-sample
  contamination (shared project state, renamed symbols bleeding across samples) is
  exactly what you don't want when triaging unknown malware.

We keep **one Ghidra scope per project**, and make it per-project-bound and warm.

## Recommended architecture: per-project sample binding + warm per-project Ghidra

### A. Per-project sample binding

1. **A structured per-project sample reference.** Today `origin` is free text
   ("Sample at /samples/9f2a…"). Parsing it is fragile. Add a structured, optional
   field the analyst sets at project creation — e.g. `sample_path` (an absolute
   path **inside** the read-only sample mount), validated server-side to live under
   a configured mount root and to contain no `..`. (Alternatively a more generic
   `project.mcp_vars: {key: value}` map if we want this to generalize beyond
   Ghidra; see Open questions.)

2. **Template placeholders in `mcp_servers`.** Allow a small, closed set of
   placeholders in `args`/`env`, resolved by the dispatcher per project when it
   builds the exec:
   - `{sample_path}` → the project's sample reference
   - `{project_id}` → the Cairn project id
   - `{ghidra_project_dir}` → the per-project writable Ghidra project dir (see B)

   ```yaml
   mcp_servers:
     ghidra:
       command: "ghidra-mcp"
       args: ["--headless", "--extension-jar", "/opt/ghidramcp/GhidraMCP.jar",
              "--project", "{ghidra_project_dir}", "--binary", "{sample_path}"]
       env: { GHIDRA_INSTALL_DIR: "/opt/ghidra" }
   ```

3. **Resolve at the task seam.** `mcp_config_argv` gains a resolved
   `template_vars: dict[str, str]` argument; `build_execute` / `build_conclude`
   thread it through. The task layer (which already has `project`) builds the map.
   A placeholder with no value is a hard error at launch (fail closed), never an
   empty string handed to Ghidra. Unknown placeholders are rejected at config load.

This alone fixes problem (1): N projects, N samples, one dispatcher — each
project's own container launches Ghidra against its own sample.

### B. Warm, persistent per-project analysis

Pay auto-analysis once per sample, reuse it across that project's tasks and across
restarts. Two ways, not mutually exclusive:

- **Persisted Ghidra project dir (simplest).** GhidraMCP headless takes
  `--project DIR` to keep the imported/analyzed program between runs. Give each
  project a **writable** dir (e.g. `/ghidra-projects/{project_id}`) on a per-project
  volume — separate from the read-only sample mount. The first task's import +
  analysis is saved; later tasks that pass the same `--project` reuse it instead of
  re-analyzing. Needs: a writable mount (today `container.mounts` is read-only by
  design; we add a writable scratch mount or a per-project named volume) and
  project-dir **locking** so two concurrent tasks don't import at once.

- **Long-lived in-container GhidraMCP over HTTP (warmer).** Start one GhidraMCP
  per container as a streamable-HTTP server (GhidraMCP supports
  `--transport streamable-http --mcp-host 127.0.0.1 --mcp-port …`), kept alive by
  the container's `sleep infinity`, analysis loaded once. Workers then use the
  **`url` transport already in `McpServerConfig`** (`type: http`,
  `url: http://127.0.0.1:8081/mcp`) instead of stdio. The server stays warm across
  task execs within the project. This leans on the `url`/`type` field PR #8 already
  shipped — that field exists precisely for this.

### C. Standalone bridge service (deferred, but the hook is in place)

A GhidraMCP service outside the project containers, reached over the `url`
transport, is a valid future option (central analysis cache, GPU/decompiler
scaling). It reintroduces the isolation/current-program problems above, so it is
**deferred**. Worth noting only because PR #8's `url` transport means no new config
surface is needed to adopt it later.

## Cross-cutting concerns

- **Safety (unchanged invariant): static only.** Ghidra imports and analyzes; it
  never executes. The sample mount stays `read_only: true`. The new **writable**
  Ghidra-project dir must hold only Ghidra's own project database — never a path the
  sample bytes are written back to, and never shared across projects.
- **Isolation.** One Ghidra scope per project. The writable project dir is keyed by
  `{project_id}`; nothing is shared between projects. On `completed_action: remove`,
  the project dir is torn down with the container; on `stop`, it persists for
  post-hoc inspection (matches today's container behavior).
- **Concurrency.** A project can run several tasks at once
  (`max_project_workers`). With the persisted-dir approach, concurrent imports into
  one Ghidra project collide — need a per-project import lock (first task analyzes,
  others wait for the warm project). The long-lived-HTTP approach centralizes this
  in one server process and sidesteps the file lock.
- **Resource / time caps.** Auto-analysis can run long or hang on a hostile sample.
  Cap it (Ghidra analysis timeout + the existing task `timeout`), and surface a
  clear "analysis did not complete" fact rather than a silent hang.
- **Failure modes.** Analysis timeout, Ghidra crash, corrupt/partial project dir on
  restart. Each should degrade to the CLI fallback (`radare2`/`objdump`) the
  prompts already describe, not wedge the project.

## Concrete change list (when we build it)

- **Server/protocol:** optional structured `sample_path` (or generic `mcp_vars`)
  on a project; validation that it resolves under a configured mount root.
- **Config (`config.py`):** allow the closed placeholder set in `mcp_servers`
  `args`/`env`; reject unknown placeholders at load.
- **Adapter (`claudecode.py`):** `mcp_config_argv(worker, template_vars)`;
  substitute placeholders; fail closed on a missing value.
- **Task layer (`tasks/*.py`, `workers/base.py`):** build `template_vars` from the
  in-scope `project` and thread it into `build_execute`/`build_conclude`.
- **Runtime (`containers.py`):** B1 needs no new mount — the per-project
  container's own writable layer under `{project_scratch_dir}` suffices, torn down
  with the container per `completed_action`. A writable named volume is only
  needed if warm state must survive container *removal* (future).
- **Image (`container/malware-re/Dockerfile`):** either keep stdio + `--project`,
  or add an entrypoint that starts a warm streamable-HTTP GhidraMCP once per
  container.
- **Docs/example:** update the guide's caveat and the example once a path is
  chosen.

## Open questions for direction

1. **Sample reference shape:** a Ghidra-specific `sample_path`, or a generic
   per-project `mcp_vars` map (future-proofs radare2/other servers, but more
   surface)?
2. **Warm strategy:** persisted `--project` dir (less moving parts) vs. long-lived
   in-container HTTP GhidraMCP (warmest, uses the `url` transport)? Or ship the
   persisted-dir version first and layer HTTP later?
3. **Writable volume:** per-project named Docker volume vs. a writable bind under a
   host scratch root? (Affects cleanup and host disk management.)
4. **Scope of the first increment:** is per-project binding (A) alone a worthwhile
   first PR — many samples, one dispatcher, re-analysis cost accepted — with warm
   persistence (B) as a fast follow?

## Suggested phasing

1. **Per-project sample binding (A). ✅ Implemented.** Generic `mcp_vars` +
   placeholder templating + task-layer threading. Delivers "many samples, one
   dispatcher." Re-analysis per task is accepted and documented.
2. **Warm persistence (B1): persisted `--project` dir. ✅ Implemented.** The
   `{project_scratch_dir}` builtin resolves to a per-project, container-local path
   that is stable across the project's task execs, so Ghidra reuses its saved
   analysis. No writable *mount* is needed — the per-project container's own
   writable layer holds it, torn down per `completed_action`. **Caveat:** Ghidra
   locks a `--project`, so this is safe only with `max_project_workers: 1` (or a
   distinct scratch dir per concurrent task, which forgoes reuse). Whether
   GhidraMCP headless auto-creates the dir and reuses analysis is left to verify
   in-lab (same bar as the image recipe).
3. **Warm persistence (B2): long-lived HTTP GhidraMCP** over the `url` transport —
   one server per container holds the analyzed program in memory, so concurrent
   tasks share it without the project-lock contention of B1. This needs the
   dispatcher to start/stop an in-container service (a new concept: lifecycle,
   health, teardown, and passing it the per-project `{sample_path}`), so it wants
   its own design pass before implementation.
4. **(Later, optional) standalone bridge service (C)** if central scaling is ever
   needed.
