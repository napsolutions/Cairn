from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from cairn.dispatcher.config import (
    DispatchConfig,
    WorkerConfig,
    resolve_mock_behavior,
    validate_prompt_resources,
)
from cairn.dispatcher.workers.adapters.claudecode import ClaudeCodeDriver
from cairn.dispatcher.workers.adapters.codex import CodexDriver
from cairn.dispatcher.workers.adapters.pi import PiDriver

from conftest import make_config


def test_dispatch_config_merges_common_env_with_worker_override() -> None:
    payload = make_config().model_dump()
    payload["common_env"] = {"SHARED": "common", "OVERRIDE": "common"}
    payload["workers"][0]["env"] = {"OVERRIDE": "worker"}

    config = DispatchConfig.model_validate(payload)

    assert config.workers[0].env["SHARED"] == "common"
    assert config.workers[0].env["OVERRIDE"] == "worker"


def test_dispatch_config_defaults_worker_healthcheck_and_rejects_unknown_mode() -> None:
    payload = make_config().model_dump()
    payload["runtime"].pop("worker_healthcheck")

    assert DispatchConfig.model_validate(payload).runtime.worker_healthcheck == "startup_only"

    payload["runtime"]["worker_healthcheck"] = "sometimes"
    with pytest.raises(ValidationError):
        DispatchConfig.model_validate(payload)


def test_dispatch_config_rejects_duplicate_workers_and_excess_project_parallelism() -> None:
    payload = make_config().model_dump()
    payload["workers"].append(dict(payload["workers"][0]))
    with pytest.raises(ValidationError, match="worker names must be unique"):
        DispatchConfig.model_validate(payload)

    payload = make_config().model_dump()
    payload["runtime"]["max_project_workers"] = 3
    with pytest.raises(ValidationError, match="max_project_workers cannot exceed max_workers"):
        DispatchConfig.model_validate(payload)


def test_pi_worker_rejects_invalid_context_window() -> None:
    with pytest.raises(ValidationError, match="PI_MODEL_CONTEXT_WINDOW must be greater than 0"):
        WorkerConfig.model_validate(
            {
                "name": "pi",
                "type": "pi",
                "task_types": ["explore"],
                "max_running": 1,
                "priority": 0,
                "env": {
                    "PI_MODEL": "model",
                    "PI_BASE_URL": "http://api",
                    "PI_API_KEY": "secret",
                    "PI_PROVIDER_API": "openai-completions",
                    "PI_MODEL_CONTEXT_WINDOW": "0",
                },
            }
        )


def test_mock_worker_rejects_unknown_phase_configuration() -> None:
    with pytest.raises(ValidationError, match="unsupported mock env keys"):
        WorkerConfig.model_validate(
            {
                "name": "mock",
                "type": "mock",
                "task_types": ["explore"],
                "max_running": 1,
                "priority": 0,
                "env": {"MOCK_UNKNOWN": "{}"},
            }
        )


def test_bundled_prompt_groups_have_required_placeholders() -> None:
    validate_prompt_resources("default")
    validate_prompt_resources("mock")
    validate_prompt_resources("malware-re")


def test_malware_re_static_example_config_loads() -> None:
    from pathlib import Path

    from cairn.dispatcher.config import DispatchConfig

    example = (
        Path(__file__).resolve().parents[2]
        / "docs"
        / "examples"
        / "dispatch.malware-re-static.yaml"
    )
    config = DispatchConfig.load(example)

    assert config.runtime.prompt_group == "malware-re"
    assert config.container is not None and config.container.network_mode != "none"
    assert config.tasks.verify is not None
    # Every worker in the static example must be able to run the graph loop.
    for worker in config.workers:
        assert {"reason", "explore"} <= set(worker.task_types)
    # Samples reach the analyst via a read-only bind mount, not a baked-in image.
    sample_mounts = [m for m in config.container.mounts if m.target == "/samples"]
    assert len(sample_mounts) == 1 and sample_mounts[0].read_only is True
    # Ghidra is wired as an MCP server on every worker, and its {sample_path}
    # placeholder is resolved per project from mcp_vars at launch.
    for worker in config.workers:
        assert "ghidra" in worker.mcp_servers
        assert worker.mcp_servers["ghidra"].command == "ghidra-mcp"
        # Without the project's sample_path the launch fails closed.
        with pytest.raises(ValueError, match="sample_path"):
            ClaudeCodeDriver().build_execute(worker, "p", "s")
        argv = ClaudeCodeDriver().build_execute(
            worker,
            "p",
            "s",
            {
                "sample_path": "/samples/abc",
                "project_id": "proj_001",
                "project_scratch_dir": "/tmp/cairn/scratch/proj_001",
            },
        ).argv
        assert "--mcp-config" in argv and "--strict-mcp-config" in argv
        payload = json.loads(argv[argv.index("--mcp-config") + 1])
        ghidra_args = payload["mcpServers"]["ghidra"]["args"]
        assert "/samples/abc" in ghidra_args
        assert "/tmp/cairn/scratch/proj_001" in ghidra_args
        assert not any("{" in a for a in ghidra_args)


def test_verify_task_config_is_optional_and_bounds_min_confidence() -> None:
    payload = make_config().model_dump()
    payload["tasks"].pop("verify")
    # Verify is opt-in: a config that omits it is valid and leaves verify off.
    assert DispatchConfig.model_validate(payload).tasks.verify is None

    payload["tasks"]["verify"] = {"timeout": 10, "conclude_timeout": 5, "min_confidence": 0.5}
    config = DispatchConfig.model_validate(payload)
    assert config.tasks.verify is not None
    assert config.tasks.verify.min_confidence == 0.5

    for bad in (0.0, 1.5):
        payload["tasks"]["verify"]["min_confidence"] = bad
        with pytest.raises(ValidationError):
            DispatchConfig.model_validate(payload)


def test_container_mount_config_validates_paths_and_defaults() -> None:
    from cairn.dispatcher.config import MountConfig

    mount = MountConfig.model_validate({"source": "  /srv/samples  ", "target": "/samples"})
    assert mount.source == "/srv/samples"
    assert mount.target == "/samples"
    assert mount.read_only is True

    for bad in (
        {"source": "rel", "target": "/s"},
        {"source": "/a/../b", "target": "/s"},
        {"source": "/a", "target": "/"},
        {"source": "/a", "target": "   "},
    ):
        with pytest.raises(ValidationError):
            MountConfig.model_validate(bad)


def test_container_rejects_duplicate_mount_targets() -> None:
    payload = make_config().model_dump()
    payload["container"]["mounts"] = [
        {"source": "/a", "target": "/samples"},
        {"source": "/b", "target": "/samples"},
    ]
    with pytest.raises(ValidationError, match="mount targets must be unique"):
        DispatchConfig.model_validate(payload)


def test_mock_behavior_resolves_verify_phases() -> None:
    behavior = resolve_mock_behavior("mock", {})
    assert "verify_execute" in behavior
    assert "verify_conclude" in behavior
    assert behavior["verify_execute"]["outcomes"]["fact"] == 1.0


def test_pi_driver_models_json_and_execute_argv_include_context_window_and_tools() -> None:
    worker = WorkerConfig.model_validate(
        {
            "name": "pi-worker",
            "type": "pi",
            "task_types": ["explore"],
            "max_running": 1,
            "priority": 0,
            "env": {
                "PI_MODEL": "model",
                "PI_BASE_URL": "http://api",
                "PI_API_KEY": "secret",
                "PI_PROVIDER_API": "openai-completions",
                "PI_MODEL_CONTEXT_WINDOW": "131072",
            },
        }
    )

    result = PiDriver().build_execute(worker, "prompt", None)
    models = json.loads(result.argv[5])

    assert models["providers"]["cairn"]["models"][0]["contextWindow"] == 131072
    assert "--tools" in result.argv
    assert result.argv[-2:] == ["-p", "prompt"]


def test_codex_driver_execute_argv_passes_model_endpoint_and_prompt() -> None:
    worker = WorkerConfig.model_validate(
        {
            "name": "codex",
            "type": "codex",
            "task_types": ["reason"],
            "max_running": 1,
            "priority": 0,
            "env": {
                "CODEX_MODEL": "gpt-test",
                "CODEX_BASE_URL": "http://api/v1",
                "OPENAI_API_KEY": "secret",
            },
        }
    )

    argv = CodexDriver().build_execute(worker, "prompt", None).argv

    assert "--model" in argv
    assert "gpt-test" in argv
    assert 'model_providers.cairn.base_url="http://api/v1"' in argv
    assert argv[-2:] == ["--", "prompt"]


def _claudecode_worker(mcp_servers: dict | None = None) -> WorkerConfig:
    payload = {
        "name": "cc",
        "type": "claudecode",
        "task_types": ["explore"],
        "max_running": 1,
        "priority": 0,
        "env": {
            "ANTHROPIC_MODEL": "model",
            "ANTHROPIC_BASE_URL": "http://api",
            "ANTHROPIC_AUTH_TOKEN": "secret",
        },
    }
    if mcp_servers is not None:
        payload["mcp_servers"] = mcp_servers
    return WorkerConfig.model_validate(payload)


def test_mcp_server_config_validates_transport() -> None:
    from cairn.dispatcher.config import McpServerConfig

    stdio = McpServerConfig.model_validate(
        {"command": "ghidra-mcp", "args": ["--headless"], "env": {"GHIDRA_INSTALL_DIR": "/opt/ghidra"}}
    )
    assert stdio.command == "ghidra-mcp"

    remote = McpServerConfig.model_validate({"type": "http", "url": "http://127.0.0.1:8081/mcp"})
    assert remote.url.endswith("/mcp")

    for bad in (
        {},  # neither command nor url
        {"command": "x", "url": "http://h"},  # both
        {"url": "http://h", "args": ["--x"]},  # url with args
        {"url": "http://h", "type": "stdio"},  # url with stdio type
        {"command": "x", "type": "http"},  # command with remote type
    ):
        with pytest.raises(ValidationError):
            McpServerConfig.model_validate(bad)


def test_worker_rejects_mcp_servers_on_non_claudecode() -> None:
    with pytest.raises(ValidationError, match="only supported for claudecode"):
        WorkerConfig.model_validate(
            {
                "name": "codex",
                "type": "codex",
                "task_types": ["reason"],
                "max_running": 1,
                "priority": 0,
                "env": {
                    "CODEX_MODEL": "m",
                    "CODEX_BASE_URL": "http://api/v1",
                    "OPENAI_API_KEY": "secret",
                },
                "mcp_servers": {"ghidra": {"command": "ghidra-mcp"}},
            }
        )


def test_claudecode_driver_emits_mcp_config_flags() -> None:
    worker = _claudecode_worker(
        {
            "ghidra": {
                "command": "ghidra-mcp",
                "args": ["--headless", "--binary", "/samples/target"],
                "env": {"GHIDRA_INSTALL_DIR": "/opt/ghidra"},
            }
        }
    )

    for argv in (
        ClaudeCodeDriver().build_execute(worker, "prompt", "sess").argv,
        ClaudeCodeDriver().build_conclude(worker, "prompt", "sess"),
    ):
        assert "--mcp-config" in argv
        assert "--strict-mcp-config" in argv
        # The flags sit before the -p terminator so the prompt stays last.
        assert argv.index("--mcp-config") < argv.index("-p")
        payload = json.loads(argv[argv.index("--mcp-config") + 1])
        ghidra = payload["mcpServers"]["ghidra"]
        assert ghidra["type"] == "stdio"
        assert ghidra["command"] == "ghidra-mcp"
        assert ghidra["args"] == ["--headless", "--binary", "/samples/target"]
        assert ghidra["env"]["GHIDRA_INSTALL_DIR"] == "/opt/ghidra"
        assert argv[-3:] == ["-p", "--", "prompt"]


def test_claudecode_driver_without_mcp_servers_has_no_flags() -> None:
    argv = ClaudeCodeDriver().build_execute(_claudecode_worker(), "prompt", "sess").argv
    assert "--mcp-config" not in argv
    assert "--strict-mcp-config" not in argv


def test_mcp_config_substitutes_placeholders_from_template_vars() -> None:
    worker = _claudecode_worker(
        {"ghidra": {"command": "ghidra-mcp", "args": ["--binary", "{sample_path}"],
                    "env": {"TAG": "{project_id}"}}}
    )
    argv = ClaudeCodeDriver().build_conclude(
        worker, "p", "sess", {"sample_path": "/samples/x", "project_id": "proj_007"}
    )
    payload = json.loads(argv[argv.index("--mcp-config") + 1])
    ghidra = payload["mcpServers"]["ghidra"]
    assert ghidra["args"] == ["--binary", "/samples/x"]
    assert ghidra["env"]["TAG"] == "proj_007"


def test_mcp_config_missing_placeholder_fails_closed() -> None:
    worker = _claudecode_worker(
        {"ghidra": {"command": "ghidra-mcp", "args": ["--binary", "{sample_path}"]}}
    )
    with pytest.raises(ValueError, match="sample_path"):
        ClaudeCodeDriver().build_execute(worker, "p", "sess", {"project_id": "proj_001"})


def test_worker_template_vars_include_builtins() -> None:
    from cairn.dispatcher.tasks.common import worker_template_vars
    from cairn.server.models import ProjectDetail, ProjectMeta

    project = ProjectDetail(
        project=ProjectMeta(
            id="proj_042",
            title="t",
            status="active",
            bootstrap_enabled=True,
            created_at="2026-01-01T00:00:00Z",
            mcp_vars={"sample_path": "/samples/x"},
        ),
        facts=[],
        intents=[],
        hints=[],
    )
    tvars = worker_template_vars(project)
    assert tvars["sample_path"] == "/samples/x"
    assert tvars["project_id"] == "proj_042"
    assert tvars["project_scratch_dir"] == "/tmp/cairn/scratch/proj_042"


def test_mcp_server_config_rejects_bad_placeholder_syntax() -> None:
    from cairn.dispatcher.config import McpServerConfig

    for bad in (
        {"command": "x", "args": ["{Bad}"]},        # uppercase
        {"command": "x", "args": ["{sample path}"]},  # space
        {"command": "{1st}"},                         # leading digit
    ):
        with pytest.raises(ValidationError):
            McpServerConfig.model_validate(bad)
