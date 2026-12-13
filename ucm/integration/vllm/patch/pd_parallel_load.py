"""vLLM V1 adaptation for shared-store P/D loads.

vLLM normally reserves exactly the external hit. A staged receive needs room
for the final window from the start, but must only advertise the actual hit.
Keep the allocator, its admission checks and its zeroing fences intact.
"""

from functools import wraps

from ucm.integration.vllm.patch.utils import patch_or_inject


def bind_parallel_loads(manager, parallel, scheduler_module):
    scheduler = scheduler_module.Scheduler
    _install_request_errors(scheduler_module)
    if manager is None or not hasattr(scheduler, "_handle_failed_recving"):
        return False

    allocate = manager.allocate_slots

    @wraps(allocate)
    def allocate_slots(request, *args, **kwargs):
        if kwargs.get("delay_cache_blocks"):
            reservation = parallel.reservation(request.request_id)
            if reservation is not None:
                kwargs["num_external_computed_tokens"] = reservation
        return allocate(request, *args, **kwargs)

    patch_or_inject(manager, "allocate_slots", allocate_slots)
    return True


def _install_request_errors(mod):
    """Finish visibility failures, including cold requests with no worker I/O.

    The connector may discover an error while iterating the waiting queue.
    Remove those requests only at the scheduler's next output boundary.
    """
    original = mod.Scheduler.update_from_output
    if getattr(original, "_ucm_pd_errors", False):
        return

    @wraps(original)
    def update_from_output(self, *args, **kwargs):
        parallel = getattr(self.connector, "_pd_parallel", None)
        if not parallel or not parallel.errors:
            return original(self, *args, **kwargs)

        failed = self.finish_requests(
            set(parallel.errors), mod.RequestStatus.FINISHED_ERROR
        )
        outputs = original(self, *args, **kwargs)
        for req in failed:
            output = outputs.setdefault(req.client_index, mod.EngineCoreOutputs())
            output.outputs.append(
                mod.EngineCoreOutput(
                    request_id=req.request_id,
                    new_token_ids=[],
                    finish_reason=req.get_finished_reason(),
                    events=req.take_events(),
                    trace_headers=req.trace_headers,
                )
            )
        return outputs

    update_from_output._ucm_pd_errors = True
    patch_or_inject(mod.Scheduler, "update_from_output", update_from_output)
