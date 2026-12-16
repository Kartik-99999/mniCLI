"""Validated DAG builder and event-driven scheduler for OmniCLI pipelines.

Resolves REL-02 (fail closed on duplicate step IDs, missing dependencies,
self-dependencies, and cycles across both sequential and parallel modes;
transitive downstream skip on failure) and supplies deterministic predecessor
tracking for REL-03 (`{prev}` disambiguation).
"""

import concurrent.futures
from dataclasses import dataclass
import heapq
from typing import Callable, Dict, List, Optional, Set, Tuple

from omnicli.models import Step, StepResult
from omnicli.runtime_proc import CancelToken


class DAGError(ValueError):
    """Raised when a pipeline dependency graph is invalid (cycle, missing/duplicate ID)."""

    def __init__(self, message: str, *, cycle_ids: Optional[List[str]] = None) -> None:
        super().__init__(message)
        self.cycle_ids = list(cycle_ids or [])


@dataclass
class DAGPlan:
    steps_by_id: Dict[str, Step]
    index_by_id: Dict[str, int]
    deps: Dict[str, List[str]]
    dependents: Dict[str, List[str]]
    topo_order: List[str]
    layers: List[List[Step]]


AMBIGUOUS_PREV = "__AMBIGUOUS_PREV__"


def validate_and_build(steps: List[Step]) -> DAGPlan:
    """Validate step IDs/dependencies with Kahn's algorithm; never falls back on cycles."""
    steps_by_id: Dict[str, Step] = {}
    index_by_id: Dict[str, int] = {}
    for idx, step in enumerate(steps):
        if not step.id or not str(step.id).strip():
            raise DAGError(f"Step at index {idx} has an empty id")
        if step.id in steps_by_id:
            raise DAGError(f"Duplicate step id '{step.id}'")
        steps_by_id[step.id] = step
        index_by_id[step.id] = idx

    deps: Dict[str, List[str]] = {}
    dependents: Dict[str, List[str]] = {sid: [] for sid in steps_by_id}
    in_degree: Dict[str, int] = {}

    for step in steps:
        raw_deps = list(dict.fromkeys(step.depends_on or []))
        for dep in raw_deps:
            if dep == step.id:
                raise DAGError(f"Self-dependency on step '{step.id}'", cycle_ids=[step.id])
            if dep not in steps_by_id:
                raise DAGError(f"Step '{step.id}' depends on missing step '{dep}'")
        deps[step.id] = raw_deps
        in_degree[step.id] = len(raw_deps)
        for dep in raw_deps:
            dependents[dep].append(step.id)

    heap: List[Tuple[int, str]] = []
    depth: Dict[str, int] = {}
    for sid, deg in in_degree.items():
        if deg == 0:
            heapq.heappush(heap, (index_by_id[sid], sid))
            depth[sid] = 0

    topo_order: List[str] = []
    while heap:
        _, sid = heapq.heappop(heap)
        topo_order.append(sid)
        cur_depth = depth.get(sid, 0)
        for child_id in dependents[sid]:
            depth[child_id] = max(depth.get(child_id, 0), cur_depth + 1)
            in_degree[child_id] -= 1
            if in_degree[child_id] == 0:
                heapq.heappush(heap, (index_by_id[child_id], child_id))

    if len(topo_order) != len(steps):
        visited = set(topo_order)
        stuck = [s.id for s in steps if s.id not in visited]
        raise DAGError(
            f"Dependency cycle detected involving steps: {', '.join(stuck)}",
            cycle_ids=stuck,
        )

    max_depth = max(depth.values(), default=-1)
    layers: List[List[Step]] = []
    for d in range(max_depth + 1):
        layer = [s for s in steps if depth.get(s.id) == d]
        if layer:
            layers.append(layer)

    return DAGPlan(
        steps_by_id=steps_by_id,
        index_by_id=index_by_id,
        deps=deps,
        dependents=dependents,
        topo_order=topo_order,
        layers=layers,
    )


def resolve_prev_for_step(
    step: Step,
    *,
    parallel: bool,
    seq_last_executed: Optional[str],
) -> Optional[str]:
    """Return deterministic predecessor step id for {prev}, or AMBIGUOUS_PREV on fan-in."""
    unique_deps = list(dict.fromkeys(step.depends_on or []))
    if len(unique_deps) == 1:
        return unique_deps[0]
    if len(unique_deps) > 1:
        return AMBIGUOUS_PREV
    if not parallel:
        return seq_last_executed or ""
    return ""


def _skipped_result(step_id: str, reason: str) -> StepResult:
    return StepResult(
        step_id=step_id,
        exit_code=-1,
        stdout="",
        stderr=reason,
        duration_sec=0.0,
        success=False,
        skipped=True,
        error_message=reason,
        command_executed="",
    )


def run_dag(
    plan: DAGPlan,
    execute_fn: Callable[[Step, int, int, Optional[str]], StepResult],
    *,
    parallel: bool = False,
    on_failure: str = "abort",
    max_workers: int = 8,
    cancel_token: Optional[CancelToken] = None,
    on_skip: Optional[Callable[[StepResult], None]] = None,
) -> Tuple[Dict[str, StepResult], bool]:
    """Execute a validated DAG in topological (sequential or event-driven parallel) order."""
    total = len(plan.topo_order)
    results: Dict[str, StepResult] = {}
    if total == 0:
        return results, True

    in_deg = {sid: len(plan.deps[sid]) for sid in plan.topo_order}
    failed_blockers: Dict[str, str] = {}
    overall_success = True
    seq_last_executed: Optional[str] = None
    step_counter = 0

    def _record_skip(sid: str, reason: str) -> None:
        res = _skipped_result(sid, reason)
        results[sid] = res
        if on_skip is not None:
            on_skip(res)

    def _skip_descendants(root_failed_id: str) -> None:
        queue = list(plan.dependents[root_failed_id])
        seen: Set[str] = set()
        while queue:
            cid = queue.pop(0)
            if cid in seen or cid in results:
                continue
            seen.add(cid)
            failed_blockers[cid] = root_failed_id
            _record_skip(cid, f"Skipped because upstream dependency '{root_failed_id}' failed")
            queue.extend(plan.dependents[cid])

    if not parallel:
        aborted_reason: Optional[str] = None
        for idx, sid in enumerate(plan.topo_order, start=1):
            if sid in results:
                continue
            step = plan.steps_by_id[sid]
            if aborted_reason is not None:
                _record_skip(sid, aborted_reason)
                continue
            if sid in failed_blockers:
                _record_skip(sid, f"Skipped because upstream dependency '{failed_blockers[sid]}' failed")
                continue

            prev_id = resolve_prev_for_step(step, parallel=False, seq_last_executed=seq_last_executed)
            try:
                res = execute_fn(step, idx, total, prev_id)
            except Exception as ex:
                res = StepResult(
                    step_id=sid,
                    exit_code=-1,
                    stdout="",
                    stderr=str(ex),
                    duration_sec=0.0,
                    success=False,
                    skipped=False,
                    error_message=str(ex),
                    command_executed="",
                )
                if on_skip is not None:
                    on_skip(res)
            results[sid] = res
            if not res.skipped:
                seq_last_executed = sid
            if not res.success and not step.allow_failure:
                overall_success = False
                _skip_descendants(sid)
                if on_failure == "abort":
                    aborted_reason = f"Aborted after step '{sid}' failed"
                    if cancel_token is not None:
                        cancel_token.cancel()
        return results, overall_success

    # Event-driven concurrent execution across ready DAG nodes
    ready: List[Tuple[int, str]] = [
        (plan.index_by_id[sid], sid) for sid in plan.topo_order if in_deg[sid] == 0
    ]
    heapq.heapify(ready)
    in_flight: Dict[concurrent.futures.Future, str] = {}
    workers = max(1, min(int(max_workers or 8), total))
    aborted_by: Optional[str] = None

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
    wait_on_exit = True
    try:
        while ready or in_flight:
            while ready and aborted_by is None and len(in_flight) < workers:
                _, sid = heapq.heappop(ready)
                if sid in results or sid in failed_blockers:
                    continue
                step = plan.steps_by_id[sid]
                step_counter += 1
                prev_id = resolve_prev_for_step(step, parallel=True, seq_last_executed=None)
                fut = pool.submit(execute_fn, step, step_counter, total, prev_id)
                in_flight[fut] = sid

            if not in_flight:
                while ready:
                    _, sid = heapq.heappop(ready)
                    if sid not in results:
                        _record_skip(sid, aborted_by or "Skipped due to upstream failure")
                break

            done, _ = concurrent.futures.wait(
                list(in_flight), return_when=concurrent.futures.FIRST_COMPLETED
            )
            for fut in done:
                sid = in_flight.pop(fut)
                step = plan.steps_by_id[sid]
                try:
                    res = fut.result()
                except Exception as ex:
                    res = StepResult(
                        step_id=sid,
                        exit_code=-1,
                        stdout="",
                        stderr=str(ex),
                        duration_sec=0.0,
                        success=False,
                        skipped=False,
                        error_message=str(ex),
                        command_executed="",
                    )
                    if on_skip is not None:
                        # Ensure step failure callback / registration occurs cleanly
                        on_skip(res)
                results[sid] = res

                if not res.success and not step.allow_failure:
                    overall_success = False
                    _skip_descendants(sid)
                    if on_failure == "abort" and aborted_by is None:
                        aborted_by = f"Aborted after step '{sid}' failed"
                        if cancel_token is not None:
                            cancel_token.cancel()
                else:
                    if aborted_by is None:
                        for child_id in plan.dependents[sid]:
                            if child_id in results or child_id in failed_blockers:
                                continue
                            in_deg[child_id] -= 1
                            if in_deg[child_id] == 0:
                                heapq.heappush(ready, (plan.index_by_id[child_id], child_id))

        if aborted_by is not None:
            for sid in plan.topo_order:
                if sid not in results:
                    _record_skip(sid, aborted_by)
    except BaseException:
        wait_on_exit = False
        if cancel_token is not None:
            cancel_token.cancel()
        raise
    finally:
        if wait_on_exit:
            pool.shutdown(wait=True)
        else:
            for f in list(in_flight):
                f.cancel()
            pool.shutdown(wait=False)

    return results, overall_success
