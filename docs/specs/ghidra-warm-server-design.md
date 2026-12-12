# Design: B2 — concurrent-warm Ghidra via a dispatcher-managed in-container server

> Status: **RFC**. This is increment 3 of the Ghidra bridge (B2 in
> [`ghidra-shared-bridge-design.md`](ghidra-shared-bridge-design.md)). Nothing
> here is built. It introduces a new concept — the dispatcher managing a
> long-lived service *inside* a project container — so it wants agreement before
> code.

## Problem

Increment 2 (B1) gives warm per-project analysis **only when one task runs at a
time** (`max_project_workers: 1`): headless GhidraMCP is launched per task as a
stdio subprocess, and two tasks opening the same `--project` database collide on
Ghidra's project lock. For a project that wants real concurrency — a `reason`
plus several `explore`/`verify` tasks in flight — we need Ghidra to be analyzed
**once** and **shared** across concurrent tasks without re-import and without lock
contention.

## Shape of the solution

Run **one long-lived GhidraMCP server per project container**, in HTTP
(streamable-http) mode, holding the imported+analyzed program in memory. Every
task in that project connects to it over the **`url` transport already in
`McpServerConfig`** (`type: http`, `url: http://127.0.0.1:<port>/mcp`) instead of
spawning its own stdio server. One process owns the Ghidra project, so there is
no file-lock contention between task execs, and analysis is paid once.

GhidraMCP already supports this mode (per its README):

```
ghidra-mcp --headless --transport streamable-http \
  --mcp-host 127.0.0.1 --mcp-port <port> \
  --extension-jar /opt/ghidramcp/GhidraMCP.jar \
  --binary <sample> --project <scratch>
```

The missing piece is **who starts, watches, and stops that process**. Today the
dispatcher only runs short-lived `claude -p` execs (`build_exec_process`); it has
no notion of a persistent in-container service. That is the new concept B2 adds.

## New concept: dispatcher-managed in-container services

### Config surface

A generic, per-container list of services the dispatcher keeps running inside each
project container — not Ghidra-specific, so a CyberChef service or a radare2
server fits the same shape:

```yaml
container:
  services:
    - name: "ghidra"
      command: "ghidra-mcp"
      args: ["--headless", "--transport", "streamable-http",
             "--mcp-host", "127.0.0.1", "--mcp-port", "8765",
             "--extension-jar", "/opt/ghidramcp/GhidraMCP.jar",
             "--binary", "{sample_path}", "--project", "{project_scratch_dir}"]
      env: { GHIDRA_INSTALL_DIR: "/opt/ghidra" }
      ready:                      # how the dispatcher knows it is usable
        http_get: "http://127.0.0.1:8765/mcp"   # or tcp: 127.0.0.1:8765
        timeout_seconds: 600      # Ghidra auto-analysis can be slow
```

Values take the **same `{name}` placeholders** as `mcp_servers` (increment 1),
resolved per project from `mcp_vars` + builtins — so each project's server opens
its own `{sample_path}`. A worker then points at it:

```yaml
    mcp_servers:
      ghidra: { type: http, url: "http://127.0.0.1:8765/mcp" }
```

Keeping `services` (lifecycle) separate from `mcp_servers` (how a worker reaches
tools) is deliberate: one declares a daemon, the other a client endpoint. A
worker could use an HTTP service, a stdio server, or both.

### Lifecycle

- **Start — lazily, from the task layer.** The task layer already holds the
  `Project` (and thus `mcp_vars` for placeholder resolution) and already calls
  `container_manager.ensure_running(project_id)`. Add
  `ensure_services(project, template_vars)` right after: for each declared
  service not already running in that container, resolve placeholders and start
  it **detached** (`nohup`/`setsid` via `docker exec -d`), recording a marker
  (e.g. a pidfile or a known `/tmp/cairn/services/<name>.pid`) so the next task
  sees it running and does not start a second copy. Idempotent and
  concurrency-safe via a per-container lock (mirrors `_ensure_running_lock`).
  Resolving placeholders at the task layer, not in `containers.py`, keeps the
  container manager generic — the same reason increment 1 resolves there.
- **Readiness.** After starting (or finding) the service, the task **waits for
  `ready`** before launching the agent, so the first MCP call doesn't hit a
  not-yet-listening or still-analyzing server. Poll with a timeout; on timeout,
  fail the task cleanly (and fall back to CLI tools, which the prompts already
  describe) rather than hang. Open question below: "listening" ≠ "analysis
  finished".
- **Teardown.** The service is a child of the project container, so it dies when
  the container is stopped/removed by the existing `completed_action` path — no
  separate teardown needed in the happy path. `cleanup_*` already stops/removes
  the container. We only add best-effort pid cleanup if a container is reused
  across a restart with a stale pidfile.
- **Restart / crash.** If the readiness check finds the marker but the port is
  dead (crashed server), treat it like "not running": clear the marker and start
  fresh. One restart per task attempt; if it still fails, fall back to CLI and
  surface it.

### Where the code goes

- `config.py`: `ServiceConfig` (name, command, args, env, ready) and
  `ContainerConfig.services: list[ServiceConfig]`; reuse the increment-1
  placeholder-syntax validation; validate unique service names and `ready` shape.
- `containers.py`: `start_detached_service(container_name, argv, env)` (a
  `docker exec -d` equivalent) and `service_running(container_name, name)` (check
  the pidfile + liveness); a per-container service lock.
- `tasks/common.py`: `ensure_services(container_manager, project, template_vars)`
  — resolve, start-if-absent, wait-for-ready — called by each task entry right
  after `ensure_running`, before `build_execute`.
- Example/guide: a second example (or a profile) using the HTTP service +
  `max_project_workers > 1`.

## Safety and isolation (unchanged invariants)

- **Static only.** The server imports and analyzes; it never executes the sample.
  Same hard rule as everywhere in the malware-re pack.
- **No published ports.** The server binds `127.0.0.1` *inside* the project
  container; nothing is published to the host. One container per project keeps
  servers isolated from other projects.
- **Read-only sample, per-project scratch.** The sample mount stays
  `read_only: true`; the Ghidra project lives in `{project_scratch_dir}` and is
  torn down with the container.
- **Non-secret only.** Service `env`, like `mcp_servers` `env`, is config, not
  credentials.

## Open questions / risks

1. **Readiness vs. analysis-complete.** The HTTP port likely accepts connections
   before Ghidra auto-analysis finishes. Early decompile calls would be slow or
   incomplete. Does GhidraMCP expose an "analysis done" signal we can probe, or do
   we accept a warm-up window and let the agent retry? This is the main unknown to
   settle in-lab before building.
2. **Concurrent-client semantics.** Does GhidraMCP's HTTP server serve concurrent
   requests safely (parallel read-only decompiles), and are mutating tools
   (rename) safe interleaved across tasks? If mutation isn't concurrency-safe, we
   either keep renames to one task or treat the shared program as read-mostly.
3. **One server, shared mutable state.** B1 kept per-project isolation but not
   per-task. B2 shares one analyzed program across a project's tasks — a rename by
   one task is visible to others. For RE that is usually desirable (shared
   understanding), but it is a behavior change worth stating.
4. **Resource ceiling.** One JVM + analysis per *running project* (not per task),
   bounded by `max_running_projects`. Need a per-container memory ceiling and a
   sane analysis timeout so a hostile sample can't wedge a container.
5. **Lazy vs. eager start.** Lazy (first task) avoids starting Ghidra for projects
   that never need it, but makes the first task pay the wait. Eager (at
   `ensure_running`) warms sooner but starts Ghidra for every project. Lazy is the
   proposed default.

## Phasing

1. `ServiceConfig` + `ContainerConfig.services`, validation, and the
   `start_detached_service` / `service_running` primitives (no readiness yet) —
   unit-testable without a real container.
2. `ensure_services` in the task layer + readiness polling + the per-container
   lock; wire the four task entries.
3. Example/guide for the HTTP profile; settle open questions (1) and (2) in-lab;
   document the warm-up behavior.
4. Optional later: shared services across projects, or a service pool, if a
   single JVM per project proves too heavy (ties back to option C in the bridge
   doc).

## Recommendation

Build B2 only once open questions (1) readiness and (2) concurrent-client safety
are answered in a real lab run — they decide whether the shared-server model holds
up. Until then, B1 (`max_project_workers: 1`, warm `--project` dir) is the
supported warm path, and this document is the plan to pick up when concurrency is
actually needed.
