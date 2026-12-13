"""Exercise a parallel handoff with real FAWA scheduling and controlled Store I/O."""

import sys
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from test_ucm_connector_metrics import _async_fawa_worker

from ucm.integration.vllm import hma_connector as hma
from ucm.integration.vllm import pd_parallel_load
from ucm.integration.vllm.ucm_connector import UCMConnector, UCMWorkerMetadata


def _step(*, finished=()):
    return NS(
        scheduled_new_reqs=[],
        scheduled_cached_reqs=NS(req_ids=[]),
        num_scheduled_tokens={},
        finished_req_ids=set(finished),
        preempted_req_ids=set(),
    )


@pytest.fixture
def engine(monkeypatch):
    class Scheduler:
        _handle_failed_recving = Mock()

        def update_from_output(self):
            return {}

        def finish_requests(self, ids, status):
            assert ids == {"req"}
            req.status = status
            outer.request_finished_all_groups(req, ())
            return [req]

    mod = NS(
        Scheduler=Scheduler,
        RequestStatus=NS(FINISHED_ERROR="error"),
        EngineCoreOutputs=lambda: NS(outputs=[]),
        EngineCoreOutput=NS,
    )
    monkeypatch.setattr(
        sys.modules["vllm.v1.core.sched"], "scheduler", mod, raising=False
    )
    req = NS(
        request_id="req",
        num_prompt_tokens=513,
        num_tokens=513,
        status="waiting",
        num_computed_tokens=0,
        client_index=0,
        get_finished_reason=lambda: req.status,
        take_events=list,
        trace_headers=None,
        kv_transfer_params={"do_remote_prefill": True, "ucm_pd_parallel_load": True},
    )
    kv = object.__new__(hma.UCMFAWAConnector)
    kv.is_v41_layout = kv.use_request_async_load = kv.wa_dump_block_wise = True
    kv.persist_token_threshold = kv.prefix_replay_tokens = kv.load_tokens_threshold = 0
    kv.hash_block_size = 128
    kv.window_group_ids = [1]
    kv.transient_group_ids = {2}
    kv.group_metas = {
        0: NS(token_block_size=128),
        1: NS(token_block_size=128, tail_blocks=1, tail_tokens=128),
        2: NS(),
    }
    kv.requests_meta = {}
    kv._pending_async_load_dispatches = {}
    kv._async_load_req_ids = set()
    kv._pd_save_wait_totals = {}
    kv.request_block_hasher = lambda r: list(range(r.num_tokens // 128))
    kv._prefetch_hit_key_hotness = Mock()
    kv.fa_store, kv.wa_store = object(), object()
    visible = NS(fa=2, wa=2)
    kv._rank_consistency = NS(
        lookup_on_prefix=Mock(
            side_effect=lambda s, keys: next(
                (i - 1 for i, k in enumerate(keys) if k >= visible.fa), len(keys) - 1
            )
        ),
        lookup_on_reverse=Mock(
            side_effect=lambda s, keys: next(
                (i for i, k in reversed(list(enumerate(keys))) if k < visible.wa), -1
            )
        ),
        apply_worker_meta=Mock(),
    )
    outer = object.__new__(UCMConnector)
    outer.connector = kv
    outer._vllm_config = NS(
        parallel_config=NS(tensor_parallel_size=1, pipeline_parallel_size=1),
        kv_transfer_config=NS(kv_load_failure_policy="fail"),
    )
    outer._pd_wait_since = {}
    outer._pd_loads_this_step = set()
    outer.pd_wait_timeout_s = 30
    manager = NS(allocate_slots=Mock())
    outer._kv_cache_manager = manager
    scheduler = Scheduler()
    scheduler.connector = outer
    worker = _async_fawa_worker()
    worker._pd_parked_prefixes = set()
    worker._connector_worker_meta = UCMWorkerMetadata()
    worker.fa_store.load_data.side_effect = lambda *args, **kwargs: object()
    return NS(
        outer=outer,
        kv=kv,
        req=req,
        visible=visible,
        worker=worker,
        scheduler=scheduler,
        manager=manager,
        allocate=manager.allocate_slots,
        blocks=NS(get_block_ids=lambda: ([10, 11, 12, 13], [0, 0, 0, 23], [])),
    )


def _start(e, local=0):
    external, async_load = e.outer.get_num_new_matched_tokens(e.req, local)
    assert async_load
    e.manager.allocate_slots(
        e.req,
        0,
        num_external_computed_tokens=external,
        delay_cache_blocks=True,
        reserved_blocks=17,
    )
    e.outer.update_state_after_alloc(e.req, e.blocks, external)
    e.req.num_computed_tokens = local + external
    plan = e.outer.build_connector_meta(_step())
    e.worker.bind_connector_metadata(plan)
    e.worker.start_load_kv(None)
    return plan.request_meta["req"]


def _drain(e, fail=False):
    for future in e.worker._load_wait_executor.futures.values():
        if not future.done():
            if fail:
                future.set_exception(TimeoutError())
            else:
                future.set_result(None)
    result = e.worker.get_transfer_results(set())
    e.outer.update_connector_output(
        NS(
            kv_connector_worker_meta=e.worker.build_connector_worker_meta(),
            finished_recving=result.finished_recving,
            failed_recving=result.failed_recving,
        )
    )
    return result


@pytest.mark.parametrize("local", [0, 128])
def test_prefix_and_delta_share_one_reservation_and_one_receive(engine, local):
    e = engine
    prefix = _start(e, local)
    assert e.allocate.call_args.kwargs == {
        "delay_cache_blocks": True,
        "num_external_computed_tokens": 512 - local,
        "reserved_blocks": 17,
    }
    assert prefix.load_vllm_block_ids == ([10, 11][local // 128 :], [], [])
    assert prefix.load_keys == [0, 1][local // 128 :]
    assert e.req.num_computed_tokens == 256
    e.worker.wa_store.load_data.assert_not_called()
    e.visible.fa = 4
    assert not e.outer.build_connector_meta(_step()).request_meta
    assert not _drain(e).finished_recving
    # FA is present before the final window. Do not probe the loaded prefix.
    assert not e.outer.build_connector_meta(_step()).request_meta
    e.kv._rank_consistency.lookup_on_reverse.assert_called_with(e.kv.wa_store, [3])
    e.visible.wa = 4
    e.visible.fa = 3
    assert not e.outer.build_connector_meta(_step()).request_meta
    e.kv._rank_consistency.lookup_on_prefix.assert_called_with(e.kv.fa_store, [2, 3])
    e.visible.fa = 4
    plan = e.outer.build_connector_meta(_step())
    delta = plan.request_meta["req"]
    assert delta.load_vllm_block_ids == ([12, 13], [23], [])
    assert delta.load_keys == [2, 3]
    assert not e.outer.build_connector_meta(_step()).request_meta
    e.worker.bind_connector_metadata(plan)
    e.worker.start_load_kv(None)
    assert e.worker.wa_store.load_data.call_args.args[0] == [3]
    assert e.req.num_computed_tokens == 256
    assert _drain(e).finished_recving == {"req"}
    assert not e.worker.get_transfer_results(set()).finished_recving
    assert e.req.num_computed_tokens == 512
    meta = e.kv.requests_meta["req"]
    assert (meta.total_hit_block_num, meta.token_processed) == (4, 512)
    output = _step()
    output.scheduled_new_reqs = [NS(req_id="req", block_ids=e.blocks.get_block_ids())]
    output.num_scheduled_tokens = {"req": 1}
    resumed = e.outer.build_connector_meta(output).request_meta["req"]
    assert not resumed.load_keys and not resumed.dump_keys
    assert not e.worker._pd_parked_prefixes


@pytest.mark.parametrize("tokens,expected", [(131072, 130944), (131073, 131072)])
@pytest.mark.parametrize("parallel", [True, False])
def test_aligned_limit(engine, tokens, expected, parallel):
    e = engine
    e.req.num_tokens = e.req.num_prompt_tokens = tokens
    e.req.kv_transfer_params["ucm_pd_parallel_load"] = parallel
    e.visible.fa = e.visible.wa = 1024
    assert e.outer.get_num_new_matched_tokens(e.req, 0) == (expected, True)


def test_cold_does_not_reserve_for_chunked_prefill(engine):
    e = engine
    for hit in [0, 1, 3]:
        e.visible.fa = e.visible.wa = hit
        assert e.outer.get_num_new_matched_tokens(e.req, 0) == (None, False)
        assert e.outer._pd_parallel.reservation("req") is None
    e.visible.fa = e.visible.wa = 4
    assert _start(e).pd_stage == "full"
    assert _drain(e).finished_recving == {"req"}
    assert e.worker.fa_store.load_data.call_count == 1


@pytest.mark.parametrize("cause", ["cold", "timeout", "prefix_failure", "unsupported"])
def test_request_error_never_resumes_d(engine, monkeypatch, cause):
    e = engine
    clock = [1.0]
    monkeypatch.setattr(pd_parallel_load.time, "monotonic", lambda: clock[0])
    if cause in ("cold", "unsupported"):
        e.visible.fa = 0
        e.kv.use_request_async_load = cause != "unsupported"
        assert e.outer.get_num_new_matched_tokens(e.req, 0) == (None, False)
        clock[0] += 31
        assert e.outer.get_num_new_matched_tokens(e.req, 0) == (None, False)
    else:
        _start(e)
        assert not _drain(e, fail=cause == "prefix_failure").finished_recving
        clock[0] += 31
        assert not e.outer.build_connector_meta(_step()).request_meta
    errors = e.scheduler.update_from_output()
    assert errors[0].outputs[0].finish_reason == "error"
    assert not e.scheduler.update_from_output()
    assert not e.outer._pd_parallel.receives
    assert not e.outer._pd_parallel.waiting
    assert not e.outer._pd_parallel.errors
    if cause in ("timeout", "prefix_failure"):
        e.worker.bind_connector_metadata(
            e.outer.build_connector_meta(_step(finished={"req"}))
        )
        e.worker.start_load_kv(None)
        result = e.worker.get_transfer_results({"req"})
        assert result.finished_recving == {"req"} and not result.finished_sending
        assert not e.worker._pd_parked_prefixes


def test_cancel_during_prefix_waits_for_store(engine):
    e = engine
    _start(e)
    e.outer.request_finished_all_groups(e.req, ())
    e.worker.bind_connector_metadata(
        e.outer.build_connector_meta(_step(finished={"req"}))
    )
    e.worker.start_load_kv(None)
    result = e.worker.get_transfer_results({"req"})
    assert not result.finished_recving and not result.finished_sending
    assert _drain(e).finished_recving == {"req"}
    assert not e.worker._pending_fawa_loads


def test_prefix_rank_barrier_is_independent_of_metrics(engine):
    e = engine
    e.outer._vllm_config.parallel_config.tensor_parallel_size = 2
    _start(e)
    _drain(e)
    e.visible.fa = e.visible.wa = 4
    assert not e.outer.build_connector_meta(_step()).request_meta
    e.outer.update_connector_output(
        NS(kv_connector_worker_meta=UCMWorkerMetadata(pd_prefix_done={"req": {1}}))
    )
    assert e.outer.build_connector_meta(_step()).request_meta["req"].pd_stage == "delta"


def test_actual_vllm_admission_and_resume(engine):
    from test_fawa_vllm_protocol import _engine_protocol

    e = engine
    protocol = _engine_protocol()
    manager = object.__new__(protocol.KVCacheManager)
    manager.max_model_len = 1024
    manager.retained_hit_group_ids = ()
    manager.empty_kv_cache_blocks = NS(blocks=((), (), ()))
    manager.block_pool = NS(get_num_free_blocks=Mock(side_effect=[4, 5]))
    manager.coordinator = Mock()
    manager.coordinator.get_num_blocks_to_allocate.return_value = 4
    manager.create_kv_cache_blocks = Mock(return_value=e.blocks)
    manager.cache_blocks = Mock()
    e.outer._kv_cache_manager = manager
    e.req.num_in_flight_tokens = 0
    # First admission would consume a block reserved by another sequence.
    for attempt in range(2):
        external, load_async = e.outer.get_num_new_matched_tokens(e.req, 0)
        assert (external, load_async) == (256, True)
        result = manager.allocate_slots(
            e.req,
            0,
            num_external_computed_tokens=external,
            delay_cache_blocks=load_async,
            reserved_blocks=1,
        )
        assert (
            manager.coordinator.get_num_blocks_to_allocate.call_args.kwargs[
                "num_tokens"
            ]
            == 512
        )
        if not attempt:
            assert result is None
            assert not e.outer.build_connector_meta(_step()).request_meta
    manager.coordinator.allocate_new_computed_blocks.assert_called_once()
    assert result is e.blocks
    e.outer.update_state_after_alloc(e.req, result, external)
    e.req.num_computed_tokens = external
    s = object.__new__(protocol.Scheduler)
    s.connector = e.outer
    s.kv_cache_manager = manager
    s.requests = {"req": e.req}
    s.failed_recving_kv_req_ids = set()
    s.finished_recving_kv_req_ids = set()
    s._set_kv_fetch_stage = Mock()
    s._mark_prefix_replay = Mock(return_value=0)
    s._load_restores_replay_window = Mock(return_value=True)
    for phase in ["prefix", "delta"]:
        plan = e.outer.build_connector_meta(_step())
        assert plan.request_meta["req"].pd_stage == phase
        e.worker.bind_connector_metadata(plan)
        e.worker.start_load_kv(None)
        for future in e.worker._load_wait_executor.futures.values():
            if not future.done():
                future.set_result(None)
        transfer = e.worker.get_transfer_results(set())
        s._update_from_kv_xfer_finished(
            protocol.KVConnectorOutput(
                finished_recving=transfer.finished_recving,
                failed_recving=transfer.failed_recving,
                kv_connector_worker_meta=e.worker.build_connector_worker_meta(),
            )
        )
        if phase == "prefix":
            assert (
                not s.finished_recving_kv_req_ids and e.req.num_computed_tokens == 256
            )
            e.visible.fa = e.visible.wa = 4
    manager.cache_blocks.assert_not_called()
    assert s.finished_recving_kv_req_ids == {"req"}
    s._update_waiting_for_remote_kv(e.req)
    manager.cache_blocks.assert_called_once_with(e.req, 512)
    assert e.req.num_tokens - e.req.num_computed_tokens == 1


def test_parallel_requests_have_separate_tables(engine):
    e = engine
    second = NS(**{**vars(e.req), "request_id": "other"})
    for req, ids in (
        (e.req, e.blocks),
        (second, NS(get_block_ids=lambda: ([40, 41, 42, 43], [0, 0, 0, 53], []))),
    ):
        external, _ = e.outer.get_num_new_matched_tokens(req, 0)
        e.outer.update_state_after_alloc(req, ids, external)
    prefix = e.outer.build_connector_meta(_step())
    assert prefix.request_meta["req"].load_vllm_block_ids[0] == [10, 11]
    assert prefix.request_meta["other"].load_vllm_block_ids[0] == [40, 41]
    e.outer.update_connector_output(
        NS(kv_connector_worker_meta=UCMWorkerMetadata(pd_prefix_done={"other": {0}}))
    )
    e.visible.fa = e.visible.wa = 4
    delta = e.outer.build_connector_meta(_step())
    assert list(delta.request_meta) == ["other"]
    assert delta.request_meta["other"].load_vllm_block_ids == ([42, 43], [53], [])
    assert e.outer._pd_parallel.receives["req"].stage == "prefix"


def test_delta_failure_does_not_advance_cursor_or_report_twice(engine):
    e = engine
    _start(e)
    _drain(e)
    e.visible.fa = e.visible.wa = 4
    e.worker.bind_connector_metadata(e.outer.build_connector_meta(_step()))
    e.worker.start_load_kv(None)
    for future in e.worker._load_wait_executor.futures.values():
        if not future.done():
            future.set_exception(TimeoutError())
    failed = e.worker.get_transfer_results(set())
    assert failed.finished_recving == failed.failed_recving == {"req"}
    # vLLM fails the request before consuming the aggregated receive.
    e.outer.request_finished_all_groups(e.req, ())
    e.outer.update_connector_output(
        NS(
            kv_connector_worker_meta=e.worker.build_connector_worker_meta(),
            finished_recving=failed.finished_recving,
            failed_recving=failed.failed_recving,
        )
    )
    assert e.req.num_computed_tokens == 256
    e.worker.bind_connector_metadata(
        e.outer.build_connector_meta(_step(finished={"req"}))
    )
    e.worker.start_load_kv(None)
    result = e.worker.get_transfer_results({"req"})
    assert not result.finished_sending and not result.finished_recving


@pytest.mark.parametrize(
    "flag", ["skip_reading_external_kv", "skip_reading_prefix_cache"]
)
def test_external_read_veto_does_not_leave_a_load(engine, flag):
    e = engine
    setattr(e.req, flag, True)
    assert e.outer.get_num_new_matched_tokens(e.req, 0) == (0, False)
    e.outer.update_state_after_alloc(e.req, e.blocks, 0)
    assert not e.outer.build_connector_meta(_step()).request_meta
    e.kv._rank_consistency.lookup_on_prefix.assert_not_called()


def test_local_hit_supersedes_tentative_parallel_plan(engine):
    e = engine
    assert e.outer.get_num_new_matched_tokens(e.req, 0) == (256, True)
    e.outer.update_state_after_alloc(e.req, e.blocks, 0)
    assert not e.outer.build_connector_meta(_step()).request_meta
    assert not e.outer._pd_parallel.receives
    assert not e.outer._pd_parallel.waiting
    assert not e.kv.requests_meta


def test_zero_hit_deadline_does_not_depend_on_readmission(engine, monkeypatch):
    e = engine
    clock = [1.0]
    monkeypatch.setattr(pd_parallel_load.time, "monotonic", lambda: clock[0])
    e.visible.fa = 0
    assert e.outer.get_num_new_matched_tokens(e.req, 0) == (None, False)
    clock[0] += 31
    assert not e.outer.build_connector_meta(_step()).request_meta
    assert e.scheduler.update_from_output()[0].outputs[0].finish_reason == "error"
