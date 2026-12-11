from __future__ import annotations

from concurrent.futures import Future

from cairn.dispatcher.models import ReasonCheckpoint, RunningTask
from cairn.dispatcher.protocol.client import ApiResult
from cairn.dispatcher.runtime.cancellation import TaskCancellation
from cairn.dispatcher.scheduler.loop import DispatcherLoop
from cairn.dispatcher.scheduler.worker_select import choose_worker
from cairn.server.models import Fact, Intent, ProjectSummary

from conftest import make_config, make_intent, make_project


def _loop() -> DispatcherLoop:
    loop = DispatcherLoop.__new__(DispatcherLoop)
    loop.reason_checkpoints = {}
    loop.runtime_project_ids = set()
    loop.cleanup_futures = {}
    loop._cleanup_pending = set()
    loop._inactive_cleanup_done = {}
    loop.worker_unhealthy_until = {}
    loop.worker_rejected_until = {}
    loop._log_state = {}
    loop.project_cursor = 0
    return loop


def _summary(project_id: str, status: str) -> ProjectSummary:
    return ProjectSummary(
        id=project_id,
        title=project_id,
        status=status,
        bootstrap_enabled=True,
        created_at="2026-01-01T00:00:00Z",
        fact_count=2,
        intent_count=0,
        working_intent_count=0,
        unclaimed_intent_count=0,
        hint_count=0,
    )


def test_reason_trigger_detects_new_facts_and_open_intent_completion() -> None:
    loop = _loop()
    project = make_project(intents=[make_intent()])
    loop.reason_checkpoints["proj_001"] = ReasonCheckpoint(
        fact_count=3,
        hint_count=1,
        open_intent_count=1,
    )
    project.facts.append(Fact(id="f002", description="new"))
    project.intents = []

    assert loop._reason_trigger(project) == "facts:3->4,open_intents:1->0"


def test_reason_trigger_returns_none_when_graph_is_unchanged() -> None:
    loop = _loop()
    project = make_project(intents=[make_intent()])
    loop.reason_checkpoints["proj_001"] = ReasonCheckpoint(
        fact_count=3,
        hint_count=1,
        open_intent_count=1,
    )

    assert loop._reason_trigger(project) is None


def test_refresh_runtime_projects_discards_active_and_changed_cleanup_markers() -> None:
    loop = _loop()
    loop.runtime_project_ids = {"active", "stopped", "deleted"}
    loop._inactive_cleanup_done = {
        "active": "stopped",
        "stopped": "stopped",
        "changed": "completed",
        "deleted": "completed",
    }

    loop._refresh_runtime_projects(
        [
            _summary("active", "active"),
            _summary("stopped", "stopped"),
            _summary("changed", "stopped"),
        ]
    )

    assert loop.runtime_project_ids == {"active"}
    assert loop._inactive_cleanup_done == {"stopped": "stopped"}


def test_reap_cleanup_future_records_only_successful_inactive_cleanup() -> None:
    loop = _loop()
    succeeded: Future[bool] = Future()
    failed: Future[bool] = Future()
    succeeded.set_result(True)
    failed.set_result(False)
    loop.cleanup_futures = {
        succeeded: ("container-success", "proj-success", "completed"),
        failed: ("container-failed", "proj-failed", "stopped"),
    }
    loop._cleanup_pending = {"container-success", "container-failed"}
    loop._inactive_cleanup_done = {"proj-failed": "stopped"}

    loop._reap_cleanup_futures()

    assert loop.cleanup_futures == {}
    assert loop._cleanup_pending == set()
    assert loop._inactive_cleanup_done == {"proj-success": "completed"}


def test_choose_worker_prefers_priority_then_lower_running_count() -> None:
    workers = make_config().workers
    first = workers[0].model_copy(update={"name": "first", "priority": 0})
    busy = workers[0].model_copy(update={"name": "busy", "priority": 0})
    lower_priority = workers[0].model_copy(update={"name": "lower", "priority": 1})

    ordered = choose_worker(
        [lower_priority, busy, first],
        {"busy": 2, "first": 0, "lower": 0},
    )

    assert [worker.name for worker in ordered] == ["first", "busy", "lower"]


def test_new_fact_dispatches_reason_before_unclaimed_explore_intent() -> None:
    loop = _loop()
    loop.config = make_config()
    loop.futures = {}
    project = make_project(intents=[make_intent()])
    project.intents[0].worker = None
    project.facts.append(Fact(id="f002", description="new"))
    loop.reason_checkpoints["proj_001"] = ReasonCheckpoint(
        fact_count=3,
        hint_count=1,
        open_intent_count=1,
    )
    loop.container_manager = type("Containers", (), {"container_name": lambda _self, project_id: project_id})()
    loop.client = type(
        "Client",
        (),
        {
            "get_project": lambda _self, _project_id: project,
            "export_project": lambda _self, _project_id: "graph",
        },
    )()
    dispatched: list[tuple[str, str]] = []
    loop._dispatch_reason = lambda _project, _graph, trigger: dispatched.append(("reason", trigger)) or True
    loop._dispatch_explore = lambda *_args: dispatched.append(("explore", "")) or True

    assert loop._try_dispatch_project(_summary("proj_001", "active"))
    assert dispatched == [("reason", "facts:3->4")]


def _open_intent(intent_id: str, created_at: str, priority: float | None) -> Intent:
    return Intent(
        id=intent_id,
        from_=["f001"],
        description=f"explore {intent_id}",
        creator="reasoner",
        worker=None,
        priority=priority,
        to=None,
        created_at=created_at,
    )


def test_explore_selects_highest_priority_unclaimed_intent_over_newest() -> None:
    loop = _loop()
    loop.config = make_config()
    loop.futures = {}
    high = _open_intent("i_high", "2026-01-01T00:00:02Z", 0.8)
    low = _open_intent("i_low", "2026-01-01T00:00:03Z", 0.2)
    unscored_newest = _open_intent("i_none", "2026-01-01T00:00:09Z", None)
    project = make_project(intents=[low, high, unscored_newest])
    # Current situation matches the checkpoint, so reason does not re-trigger and
    # dispatch falls through to explore selection.
    loop.reason_checkpoints["proj_001"] = ReasonCheckpoint(
        fact_count=3,
        hint_count=1,
        open_intent_count=3,
    )
    loop.container_manager = type("Containers", (), {"container_name": lambda _self, project_id: project_id})()
    loop.client = type(
        "Client",
        (),
        {
            "get_project": lambda _self, _project_id: project,
            "export_project": lambda _self, _project_id: "graph",
        },
    )()
    captured: list[Intent] = []
    loop._dispatch_reason = lambda *_args: captured.append("reason") or True  # type: ignore[arg-type]
    loop._dispatch_explore = lambda _project, _graph, intent: captured.append(intent) or True

    assert loop._try_dispatch_project(_summary("proj_001", "active"))
    assert captured == [high]


def _verify_intent(
    intent_id: str,
    from_ids: list[str],
    *,
    to: str | None = None,
    worker: str | None = None,
    created_at: str = "2026-01-01T00:00:05Z",
) -> Intent:
    return Intent(
        id=intent_id,
        from_=from_ids,
        to=to,
        description=f"verify {from_ids[0]}",
        creator="dispatcher.verify",
        worker=worker,
        created_at=created_at,
    )


def _thin_project(confidence: float | None = 0.2) -> object:
    project = make_project()
    project.facts = [
        Fact(id="origin", description="start"),
        Fact(id="goal", description="finish"),
        Fact(id="f001", description="shaky claim", confidence=confidence),
    ]
    project.intents = []
    return project


def _wire_loop_for_dispatch(loop: DispatcherLoop, project) -> None:
    loop.config = make_config()
    loop.futures = {}
    # Current graph matches the checkpoint, so reason does not re-trigger and
    # dispatch falls through past explore to the verification step.
    loop.reason_checkpoints["proj_001"] = ReasonCheckpoint(
        fact_count=len(project.facts),
        hint_count=len(project.hints),
        open_intent_count=sum(1 for intent in project.intents if intent.to is None),
    )
    loop.container_manager = type("Containers", (), {"container_name": lambda _self, project_id: project_id})()


def test_select_verify_target_picks_weakest_eligible_fact() -> None:
    loop = _loop()
    loop.config = make_config()  # min_confidence = 0.5
    project = make_project()
    project.facts = [
        Fact(id="origin", description="start"),
        Fact(id="goal", description="finish"),
        Fact(id="f001", description="a", confidence=0.4),
        Fact(id="f002", description="b", confidence=0.1),
        Fact(id="f003", description="c", confidence=0.9),  # at/above threshold: skip
        Fact(id="f004", description="d", confidence=None),  # unscored: skip
    ]
    project.intents = []

    target = loop._select_verify_target(project)

    assert target is not None and target.id == "f002"


def test_select_verify_target_skips_already_verified_and_verdict_facts() -> None:
    loop = _loop()
    loop.config = make_config()
    project = make_project()
    project.facts = [
        Fact(id="origin", description="start"),
        Fact(id="goal", description="finish"),
        Fact(id="f001", description="already checked", confidence=0.2),
        Fact(id="f002", description="is a verdict", confidence=0.3),
        Fact(id="f005", description="eligible", confidence=0.25),
    ]
    project.intents = [
        _verify_intent("v1", ["f001"], to="f009"),  # f001 already has a verify intent
        _verify_intent("v2", ["f006"], to="f002"),  # f002 is itself a verdict fact
    ]

    target = loop._select_verify_target(project)

    assert target is not None and target.id == "f005"


def test_select_verify_target_returns_none_when_nothing_is_thin() -> None:
    loop = _loop()
    loop.config = make_config()
    project = _thin_project(confidence=0.8)  # above threshold

    assert loop._select_verify_target(project) is None


def test_verify_enabled_requires_config_and_a_verify_worker() -> None:
    loop = _loop()
    base = make_config()
    loop.config = base
    assert loop._verify_enabled() is True

    loop.config = base.model_copy(
        update={
            "workers": [base.workers[0].model_copy(update={"task_types": ["reason", "explore"]})]
        }
    )
    assert loop._verify_enabled() is False

    loop.config = base.model_copy(update={"tasks": base.tasks.model_copy(update={"verify": None})})
    assert loop._verify_enabled() is False


def test_dispatch_verification_opens_intent_for_weakest_fact() -> None:
    loop = _loop()
    project = _thin_project()
    _wire_loop_for_dispatch(loop, project)

    created: list[tuple] = []

    def _create_intent(_self, pid, from_ids, description, creator, priority=None):
        created.append((pid, tuple(from_ids), description, creator))
        return ApiResult(
            201,
            {
                "id": "v100",
                "from": from_ids,
                "to": None,
                "description": description,
                "creator": creator,
                "worker": None,
                "created_at": "2026-01-01T00:00:06Z",
            },
        )

    loop.client = type(
        "Client",
        (),
        {
            "get_project": lambda _self, _pid: project,
            "export_project": lambda _self, _pid: "graph",
            "create_intent": _create_intent,
        },
    )()
    dispatched: list[Intent] = []
    loop._dispatch_verify = lambda _project, _graph, intent: dispatched.append(intent) or True

    assert loop._try_dispatch_project(_summary("proj_001", "active"))
    assert created == [("proj_001", ("f001",), "verify f001", "dispatcher.verify")]
    assert len(dispatched) == 1 and dispatched[0].id == "v100"


def test_dispatch_verification_reuses_existing_open_verify_intent() -> None:
    loop = _loop()
    project = _thin_project()
    existing = _verify_intent("v7", ["f001"])
    project.intents = [existing]
    _wire_loop_for_dispatch(loop, project)

    created: list[tuple] = []
    loop.client = type(
        "Client",
        (),
        {
            "get_project": lambda _self, _pid: project,
            "export_project": lambda _self, _pid: "graph",
            "create_intent": lambda *a, **k: created.append(a) or ApiResult(201, {}),
        },
    )()
    dispatched: list[Intent] = []
    loop._dispatch_explore = lambda *_args: dispatched.append("explore") or True
    loop._dispatch_verify = lambda _project, _graph, intent: dispatched.append(intent) or True

    assert loop._try_dispatch_project(_summary("proj_001", "active"))
    # The open verify intent was dispatched directly; no new intent was created,
    # and the explore path never claimed the verify intent.
    assert created == []
    assert dispatched == [existing]


def test_explore_frontier_wins_over_verification() -> None:
    loop = _loop()
    explore_intent = _open_intent("i_explore", "2026-01-01T00:00:03Z", 0.5)
    project = _thin_project()
    project.intents = [explore_intent]
    _wire_loop_for_dispatch(loop, project)
    loop.reason_checkpoints["proj_001"] = ReasonCheckpoint(
        fact_count=len(project.facts), hint_count=len(project.hints), open_intent_count=1
    )
    loop.client = type(
        "Client",
        (),
        {
            "get_project": lambda _self, _pid: project,
            "export_project": lambda _self, _pid: "graph",
        },
    )()
    calls: list[str] = []
    loop._dispatch_explore = lambda _project, _graph, intent: calls.append("explore") or True
    loop._dispatch_verification = lambda _project: calls.append("verify") or True

    assert loop._try_dispatch_project(_summary("proj_001", "active"))
    assert calls == ["explore"]


def test_initial_enabled_project_without_bootstrap_worker_dispatches_reason() -> None:
    loop = _loop()
    config = make_config()
    loop.config = config.model_copy(
        update={
            "workers": [
                config.workers[0].model_copy(update={"task_types": ["reason", "explore"]})
            ]
        }
    )
    loop.futures = {}
    project = make_project()
    project.facts = project.facts[:2]
    loop.container_manager = type("Containers", (), {"container_name": lambda _self, project_id: project_id})()
    loop.client = type(
        "Client",
        (),
        {
            "get_project": lambda _self, _project_id: project,
            "export_project": lambda _self, _project_id: "graph",
        },
    )()
    dispatched: list[tuple[str, str]] = []
    loop._dispatch_initial_project = lambda _project: dispatched.append(("bootstrap", "")) or True
    loop._dispatch_reason = lambda _project, _graph, trigger: dispatched.append(("reason", trigger)) or True

    assert loop._try_dispatch_project(_summary("proj_001", "active"))
    assert dispatched == [("reason", "initial")]


def test_initial_disabled_project_skips_configured_bootstrap_worker() -> None:
    loop = _loop()
    loop.config = make_config()
    loop.futures = {}
    project = make_project()
    project.project.bootstrap_enabled = False
    project.facts = project.facts[:2]
    loop.container_manager = type("Containers", (), {"container_name": lambda _self, project_id: project_id})()
    loop.client = type(
        "Client",
        (),
        {
            "get_project": lambda _self, _project_id: project,
            "export_project": lambda _self, _project_id: "graph",
        },
    )()
    dispatched: list[tuple[str, str]] = []
    loop._dispatch_initial_project = lambda _project: dispatched.append(("bootstrap", "")) or True
    loop._dispatch_reason = lambda _project, _graph, trigger: dispatched.append(("reason", trigger)) or True

    assert loop._try_dispatch_project(_summary("proj_001", "active"))
    assert dispatched == [("reason", "initial")]


def test_initial_enabled_project_without_bootstrap_worker_skips_bootstrap() -> None:
    loop = _loop()
    config = make_config()
    loop.config = config.model_copy(
        update={
            "workers": [
                config.workers[0].model_copy(update={"task_types": ["reason", "explore"]})
            ]
        }
    )
    project = make_project()
    project.project.bootstrap_enabled = True
    project.facts = project.facts[:2]

    assert not loop._project_requires_bootstrap(project)


def test_initial_enabled_project_keeps_existing_bootstrap_intent_when_workers_change() -> None:
    loop = _loop()
    config = make_config()
    loop.config = config.model_copy(
        update={
            "workers": [
                config.workers[0].model_copy(update={"task_types": ["reason", "explore"]})
            ]
        }
    )
    project = make_project(intents=[make_intent()])
    project.project.bootstrap_enabled = True
    project.facts = project.facts[:2]
    project.intents[0].description = "bootstrap"
    project.intents[0].creator = "dispatcher.bootstrap"
    project.intents[0].from_ = ["origin"]

    assert loop._project_requires_bootstrap(project)


def test_cancel_inactive_tasks_marks_stopped_and_deleted_projects() -> None:
    loop = _loop()
    stopped = TaskCancellation()
    deleted = TaskCancellation()
    loop.futures = {
        Future(): RunningTask("stopped", "explore", "worker", stopped),
        Future(): RunningTask("deleted", "reason", "worker", deleted),
    }

    loop._cancel_inactive_tasks([_summary("stopped", "stopped")])

    assert stopped.reason == "stopped"
    assert deleted.reason == "deleted"


def test_initialize_reason_checkpoint_only_for_active_projects_with_open_intents() -> None:
    loop = _loop()
    active = _summary("active", "active")
    active.unclaimed_intent_count = 1

    loop._initialize_reason_checkpoints(
        [
            active,
            _summary("idle", "active"),
            _summary("stopped", "stopped"),
        ]
    )

    assert loop.reason_checkpoints == {
        "active": ReasonCheckpoint(fact_count=2, hint_count=0, open_intent_count=1)
    }


def test_select_worker_reports_busy_unhealthy_rejected_and_unsupported_workers(monkeypatch) -> None:
    loop = _loop()
    base = make_config()
    busy = base.workers[0].model_copy(update={"name": "busy", "task_types": ["reason"]})
    unhealthy = base.workers[0].model_copy(update={"name": "unhealthy", "task_types": ["reason"]})
    rejected = base.workers[0].model_copy(update={"name": "rejected", "task_types": ["reason"]})
    unsupported = base.workers[0].model_copy(update={"name": "unsupported", "task_types": ["explore"]})
    loop.config = base.model_copy(update={"workers": [busy, unhealthy, rejected, unsupported]})
    loop.futures = {Future(): RunningTask("proj", "reason", "busy", TaskCancellation())}
    loop.worker_unhealthy_until = {"unhealthy": 110.0}
    loop.worker_rejected_until = {("proj", "reason", "rejected"): 120.0}
    monkeypatch.setattr("cairn.dispatcher.scheduler.loop.time.time", lambda: 100.0)

    selection = loop._select_worker("proj", "reason")

    assert selection.worker is None
    assert selection.blocked_busy == ["busy(1/1)"]
    assert selection.blocked_unhealthy == ["unhealthy(10.0s)"]
    assert selection.blocked_rejected == ["rejected(20.0s)"]
    assert selection.blocked_task_type == ["unsupported"]


def test_disabled_worker_healthcheck_skips_automatic_startup_but_force_runs_diagnostic() -> None:
    loop = _loop()
    config = make_config()
    loop.config = config.model_copy(
        update={"runtime": config.runtime.model_copy(update={"worker_healthcheck": "disabled"})}
    )
    calls: list[bool] = []
    loop._run_startup_healthchecks = lambda *, show_commands: calls.append(show_commands)
    loop._startup_healthchecks_checked = False

    loop.run_startup_healthchecks()

    assert calls == []
    assert loop._startup_healthchecks_checked

    loop._startup_healthchecks_checked = False
    loop.run_startup_healthchecks(show_commands=True, force=True)

    assert calls == [True]


def test_startup_only_worker_healthcheck_runs_automatic_startup_check() -> None:
    loop = _loop()
    config = make_config()
    loop.config = config.model_copy(
        update={"runtime": config.runtime.model_copy(update={"worker_healthcheck": "startup_only"})}
    )
    calls: list[bool] = []
    loop._run_startup_healthchecks = lambda *, show_commands: calls.append(show_commands)
    loop._startup_healthchecks_checked = False

    loop.run_startup_healthchecks()

    assert calls == [False]
