from __future__ import annotations

import json

from cairn.dispatcher.config import WorkerConfig
from cairn.dispatcher.workers.base import DriverResult, SeedSessionDriver
from cairn.dispatcher.workers.health import HealthResult, http_ping, proxies_from_env


ANTHROPIC_VERSION = "2023-06-01"


def mcp_config_argv(worker: WorkerConfig) -> list[str]:
    """Flags that expose the worker's configured MCP servers to the Claude Code CLI.

    Returns ``--mcp-config <json> --strict-mcp-config`` when the worker declares
    any servers, and an empty list otherwise. ``--strict-mcp-config`` makes the
    agent use only these servers, ignoring any config baked into the image, so
    the dispatcher config is the single source of truth.
    """
    if not worker.mcp_servers:
        return []
    servers: dict[str, dict[str, object]] = {}
    for name, server in worker.mcp_servers.items():
        if server.command:
            entry: dict[str, object] = {"type": "stdio", "command": server.command}
            if server.args:
                entry["args"] = list(server.args)
            if server.env:
                entry["env"] = dict(server.env)
        else:
            entry = {"type": server.type or "http", "url": server.url}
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

    def build_execute(self, worker: WorkerConfig, prompt: str, session: str | None) -> DriverResult:
        assert session is not None
        return DriverResult(
            argv=[
                "claude",
                "--session-id",
                session,
                "--dangerously-skip-permissions",
                *mcp_config_argv(worker),
                "-p",
                "--",
                prompt,
            ],
            session=session,
        )

    def build_conclude(self, worker: WorkerConfig, prompt: str, session: str) -> list[str]:
        return [
            "claude",
            "-r",
            session,
            "--dangerously-skip-permissions",
            *mcp_config_argv(worker),
            "-p",
            "--",
            prompt,
        ]
