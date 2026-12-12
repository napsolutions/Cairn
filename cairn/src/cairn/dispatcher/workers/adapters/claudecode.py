from __future__ import annotations

import json
import re

from cairn.dispatcher.config import WorkerConfig
from cairn.dispatcher.workers.base import DriverResult, SeedSessionDriver
from cairn.dispatcher.workers.health import HealthResult, http_ping, proxies_from_env


ANTHROPIC_VERSION = "2023-06-01"

_PLACEHOLDER_RE = re.compile(r"\{([a-z][a-z0-9_]*)\}")


def _substitute(value: str, template_vars: dict[str, str]) -> str:
    """Replace every {name} in value from template_vars, failing closed on a miss.

    A missing value is a hard error rather than an empty string, so a project
    without the expected mcp_vars never silently points Ghidra at nothing.
    """

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in template_vars:
            raise ValueError(
                f"mcp server placeholder {{{name}}} has no value "
                f"(set it in the project's mcp_vars)"
            )
        return template_vars[name]

    return _PLACEHOLDER_RE.sub(replace, value)


def mcp_config_argv(worker: WorkerConfig, template_vars: dict[str, str] | None = None) -> list[str]:
    """Flags that expose the worker's configured MCP servers to the Claude Code CLI.

    Returns ``--mcp-config <json> --strict-mcp-config`` when the worker declares
    any servers, and an empty list otherwise. ``--strict-mcp-config`` makes the
    agent use only these servers, ignoring any config baked into the image, so
    the dispatcher config is the single source of truth. Any ``{name}``
    placeholder in a server's command/args/env/url is resolved from
    ``template_vars`` (the project's mcp_vars plus dispatcher builtins).
    """
    if not worker.mcp_servers:
        return []
    tvars = template_vars or {}
    servers: dict[str, dict[str, object]] = {}
    for name, server in worker.mcp_servers.items():
        if server.command:
            entry: dict[str, object] = {"type": "stdio", "command": _substitute(server.command, tvars)}
            if server.args:
                entry["args"] = [_substitute(arg, tvars) for arg in server.args]
            if server.env:
                entry["env"] = {k: _substitute(v, tvars) for k, v in server.env.items()}
        else:
            assert server.url is not None
            entry = {"type": server.type or "http", "url": _substitute(server.url, tvars)}
        servers[name] = entry
    payload = json.dumps({"mcpServers": servers}, separators=(",", ":"), sort_keys=True)
    return ["--mcp-config", payload, "--strict-mcp-config"]


class ClaudeCodeDriver(SeedSessionDriver):
    type_name = "claudecode"

    def local_binary(self) -> str | None:
        return "claude"

    def check_health(self, worker: WorkerConfig, *, timeout: float) -> HealthResult:
        env = worker.env
        return http_ping(
            f"{env['ANTHROPIC_BASE_URL']}/v1/messages",
            headers={
                "Authorization": f"Bearer {env['ANTHROPIC_AUTH_TOKEN']}",
                "anthropic-version": ANTHROPIC_VERSION,
                "content-type": "application/json",
            },
            json_body={
                "model": env["ANTHROPIC_MODEL"],
                "max_tokens": 10,
                "messages": [{"role": "user", "content": "ping"}],
            },
            timeout=timeout,
            proxies=proxies_from_env(env),
        )

    def describe_health(self, worker: WorkerConfig) -> str:
        return f"POST {worker.env['ANTHROPIC_BASE_URL']}/v1/messages (model={worker.env['ANTHROPIC_MODEL']})"

    def build_execute(
        self,
        worker: WorkerConfig,
        prompt: str,
        session: str | None,
        template_vars: dict[str, str] | None = None,
    ) -> DriverResult:
        assert session is not None
        return DriverResult(
            argv=[
                "claude",
                "--session-id",
                session,
                "--dangerously-skip-permissions",
                *mcp_config_argv(worker, template_vars),
                "-p",
                "--",
                prompt,
            ],
            session=session,
        )

    def build_conclude(
        self,
        worker: WorkerConfig,
        prompt: str,
        session: str,
        template_vars: dict[str, str] | None = None,
    ) -> list[str]:
        return [
            "claude",
            "-r",
            session,
            "--dangerously-skip-permissions",
            *mcp_config_argv(worker, template_vars),
            "-p",
            "--",
            prompt,
        ]
