"""Scheduler side of a two-stage V4.1 shared-store receive."""

import time
from dataclasses import dataclass, field
from typing import Any

from ucm.logger import init_logger
from ucm.shared.metrics import ucmmetrics

logger = init_logger(__name__)


@dataclass
class _Receive:
    request: Any
    local: int
    hit: int
    target: int
    stage: str = ""
    prefix_ranks: set[int] = field(default_factory=set)
    prefix_done: float | None = None


class ParallelLoads:
    """One controller per D scheduler. Boundaries are absolute hash block counts.

    A candidate owns no blocks until allocate() binds its table. The worker
    reports prefix completion privately. Only the last phase participates in
    the engine's receive barrier, which also protects cancellation and reuse.
    """

    def __init__(self, connector, workers: int, timeout: float):
        self.kv = connector
        self.workers = workers
        self.timeout = timeout
        self.receives: dict[str, _Receive] = {}
        self.waiting: dict[str, float] = {}
        self.cold: set[str] = set()
        self.errors: set[str] = set()
        self.cancelled: set[str] = set()
        self.supported = False

    def fail(self, rid: str, reason: str):
        if rid not in self.errors:
            logger.error("UCM parallel P/D failed request_id=%s reason=%s", rid, reason)
            self.errors.add(rid)
            ucmmetrics.update_stats({f"pd_handoff_{reason}_total": 1})

    def _end_wait(self, rid):
        started = self.waiting.pop(rid, None)
        if started is not None:
            ucmmetrics.update_stats(
                {
                    "pd_parallel_visibility_seconds": time.monotonic() - started,
                    "pd_parallel_waiting_requests": len(self.waiting),
                }
            )

    def match(self, request, local_tokens: int):
        rid = request.request_id
        if rid in self.errors:
            return None, False
        kv = self.kv
        size = kv.hash_block_size
        target = kv.max_reusable_prefix_tokens(request.num_prompt_tokens) // size
        # The scheduler can retry lookup if its preceding allocation failed.
        self.receives.pop(rid, None)
        if local_tokens >= target * size:
            # Admission can be retried after another request warms local HBM.
            kv.requests_meta.pop(rid, None)
            self._end_wait(rid)
            return 0, False
        if (
            local_tokens % size
            or request.num_prompt_tokens <= kv.persist_token_threshold
        ):
            self.fail(rid, "failed")
            return None, False
        external, _ = kv.get_num_new_matched_tokens(request, local_tokens)
        local = local_tokens // size
        hit = local + external // size
        now = time.monotonic()
        if hit < target and rid not in self.waiting:
            self.waiting[rid] = now
            ucmmetrics.update_stats({"pd_parallel_waiting_requests": len(self.waiting)})
        if rid in self.waiting and now - self.waiting[rid] >= self.timeout:
            self.fail(rid, "timeout")
            return None, False
        if hit < target:
            if not external:
                self.cold.add(rid)
            # A cold request must not reserve HBM as P dumps its first chunk.
            if rid in self.cold:
                return None, False
        else:
            self._end_wait(rid)
        self.receives[rid] = _Receive(request, local, hit, target)
        return external, True

    def reservation(self, rid: str) -> int | None:
        state = self.receives.get(rid)
        if state is None or state.stage:
            return None
        return (state.target - state.local) * self.kv.hash_block_size

    def allocate(self, rid, blocks):
        state = self.receives[rid]
        state.stage = "prefix" if state.hit < state.target else "full"
        self.kv.requests_meta[rid].pd_stage = state.stage
        self.kv.update_state_after_alloc(
            state.request, blocks, (state.hit - state.local) * self.kv.hash_block_size
        )
        logger.info(
            "ucm_pd_reserve request_id=%s local=%d hit=%d target=%d",
            rid,
            state.local,
            state.hit,
            state.target,
        )

    def dispatch(self, metadata, output):
        for rid in output.finished_req_ids:
            if rid in self.cancelled:
                metadata.pd_cancelled_loads.add(rid)
                self.cancelled.remove(rid)
        for rid in output.preempted_req_ids or ():
            self.finish(rid)
        now = time.monotonic()
        # Cold requests can be skipped when the scheduler has no free slots.
        # They have no workers that could enforce a visibility timeout.
        for rid, start in self.waiting.items():
            if now - start >= self.timeout:
                self.fail(rid, "timeout")
        for rid, state in self.receives.items():
            if state.stage != "prefix" or rid in self.errors:
                continue
            if state.prefix_done is None:
                continue
            try:
                if not self.kv.pd_delta_visible(rid, state.hit, state.target):
                    continue
            except Exception:
                logger.exception("UCM delta lookup failed request_id=%s", rid)
                self.fail(rid, "failed")
                continue
            self._end_wait(rid)
            ucmmetrics.update_stats(
                {"pd_delta_wait_seconds": time.monotonic() - state.prefix_done}
            )
            state.stage = "delta"
            metadata.request_meta[rid] = self.kv.pd_delta(rid, state.hit, state.target)

    def report(self, output, worker_meta):
        if worker_meta is not None:
            for rid, ranks in worker_meta.pd_prefix_done.items():
                state = self.receives.get(rid)
                if state is None or state.stage != "prefix":
                    continue
                if rid in worker_meta.load_failed_reqs:
                    self.fail(rid, "failed")
                    continue
                state.prefix_ranks.update(ranks)
                if len(state.prefix_ranks) == self.workers:
                    state.prefix_done = time.monotonic()

        for rid in getattr(output, "finished_recving", None) or ():
            state = self.receives.pop(rid, None)
            if state is None or rid in (getattr(output, "failed_recving", None) or ()):
                continue
            # vLLM calls update_connector_output after aggregating all ranks and
            # before caching or resuming the request in the next scheduler step.
            tokens = state.target * self.kv.hash_block_size
            meta = self.kv.requests_meta[rid]
            meta.total_hit_block_num = state.target
            meta.token_processed = tokens
            state.request.num_computed_tokens = tokens
            ucmmetrics.update_stats({"pd_parallel_ready_total": 1})

    def finish(self, rid):
        state = self.receives.pop(rid, None)
        if state and state.stage:
            self.cancelled.add(rid)
        self.cold.discard(rid)
        if self.waiting.pop(rid, None) is not None:
            ucmmetrics.update_stats({"pd_parallel_waiting_requests": len(self.waiting)})
        self.errors.discard(rid)
