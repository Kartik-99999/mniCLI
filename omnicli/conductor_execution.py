"""Parallel task scheduler, verification runner, red-team pass, and task execution engine."""

from __future__ import annotations

import concurrent.futures
import datetime
import math
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from omnicli import agents as ag
from omnicli import ledger, workflows
from omnicli.conductor_prompts import (
    build_red_team_prompt,
    build_review_prompt,
    build_worker_prompt,
)
from omnicli.conductor_tasks import (
    Task,
    extract_summary,
    first_line,
    missing_dependency,
    paths_overlap,
    verify_passed,
)
from omnicli.ui import (
    BADGE_FAILED,
    BADGE_INFO,
    BADGE_SUCCESS,
    BADGE_WARN,
    c_bold,
    c_cyan,
    c_dim,
    c_magenta,
    c_yellow,
)


def ask_lead_request(
    host, kind: str, prompt: str, required_key: str,
    exclude_vendor: Optional[str] = None, workspace: Optional[Path] = None,
    validate: Optional[Callable[[Dict], str]] = None,
) -> Optional[Dict]:
    """Ask the lead for a JSON decision; on failure fall back to another healthy agent as lead."""
    with host.lock:
        cur_lead = host.lead
        candidates = [n for n in [cur_lead] + [x for x in host.healthy if x != cur_lead]
                      if exclude_vendor is None or host._vendor(n) != exclude_vendor]
    for name in candidates:
        with host.lock:
            if name in host.quota_down and float(host.quota_resets.get(name, {}).get("reset_at", 0) or 0) <= time.time():
                host.quota_down.discard(name)
                host.down.pop(name, None)
            reset_at = float(host.quota_resets.get(name, {}).get("reset_at", 0) or 0)
            if name in host.down or reset_at > time.time():
                continue
        p = prompt
        for _attempt in (1, 2):
            if not host._reserve_call():
                return None
            with host.lock:
                host._lead_calls += 1
                n = host._lead_calls
            spec = host.specs[name]
            lead_model = spec.get("_lead_model")
            lead_effort = spec.get("_lead_effort")
            if lead_model is not None or lead_effort is not None:
                spec = dict(spec)
                worker_model = spec.get("_model")
                if lead_model == "default":
                    spec.pop("_model", None)
                    if lead_effort is None:
                        spec.pop("_effort", None)
                else:
                    if lead_model:
                        spec["_model"] = lead_model
                    if lead_effort is None and lead_model and lead_model != worker_model:
                        spec.pop("_effort", None)
                if lead_effort is not None:
                    spec["_effort"] = lead_effort
            run = ag.run_agent(spec, p, "readonly", str(workspace or host.dir),
                               timeout=host.cfg.lead_timeout_min * 60,
                               log_path=host.logs / f"lead-{n:03d}-{kind}-{name}.md",
                               meta={"kind": kind, "run_dir": str(host.dir)})
            if host.stopping:
                return None
            if not run.ok:
                host.say(f"{BADGE_WARN} lead {name} failed during {kind}: {run.failure_reason()}")
                if run.quota_problem and run.quota_reset_at:
                    host._mark_quota_capped(name, run.failure_reason(), run.quota_reset_at)
                elif run.auth_problem or run.quota_problem or run.error:
                    host._mark_down(name, run.failure_reason())
                break
            data = ag.extract_json(run.output, required_key)
            error = validate(data) if validate and data is not None else ""
            if data is not None and not error:
                with host.lock:
                    if name != host.lead:
                        host.say(f"{BADGE_WARN} {host.lead} could not lead; {c_magenta(name)} is now the lead.")
                        host.lead = name
                return data
            p = prompt + "\n\n" + (error or "Your previous reply could not be parsed.") + " Reply with only the corrected JSON."
    now = time.time()
    with host.lock:
        resets = []
        for name in candidates:
            if name in host.down and name not in host.quota_down:
                continue
            raw_at = host.quota_resets.get(name, {}).get("reset_at", 0)
            try:
                reset_val = float(raw_at or 0)
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(reset_val) and reset_val > now:
                resets.append(reset_val)
    if resets and not host.stopping:
        reset_at = min(resets)
        try:
            reset_text = datetime.datetime.fromtimestamp(reset_at).astimezone().strftime("%I:%M %p").lstrip("0")
        except (OSError, OverflowError, ValueError):
            reset_text = "soon"
        host.say(f"{BADGE_WARN} All available leads are at a usage cap; waiting for {reset_text}.")
        while not host.stopping and time.time() < reset_at:
            budget_reason = host._budget_hit()
            budget_end = host._budget_end()
            if budget_reason or (budget_end is not None and reset_at >= budget_end):
                return None
            delay = max(0.0, reset_at - time.time())
            if delay <= 0:
                break
            if budget_end is not None:
                delay = min(delay, max(0.0, budget_end - time.time()))
            time.sleep(min(30.0, delay))
            if host._budget_hit():
                return None
            refreshed = ledger.active_quota_resets()
            with host.lock:
                for agent_name, entry in refreshed.items():
                    old_raw = host.quota_resets.get(agent_name, {}).get("reset_at", 0)
                    new_raw = entry.get("reset_at", 0)
                    try:
                        old_at = float(old_raw or 0)
                    except (TypeError, ValueError, OverflowError):
                        old_at = 0.0
                    try:
                        new_at = float(new_raw or 0)
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if math.isfinite(new_at) and (not math.isfinite(old_at) or new_at >= old_at):
                        host.quota_resets[agent_name] = entry
        if not host.stopping and not host._budget_hit():
            return host.ask_lead(kind, prompt, required_key, exclude_vendor=exclude_vendor,
                                 workspace=workspace, validate=validate)
    return None


def run_red_team(host, task: Task, builder: str, workspace: Path, on_line=None) -> None:
    """Ask an independent provider to add adversarial tests before normal verification."""
    if not host.cfg.red_team:
        return
    builder_vendor = host._vendor(builder)
    with host.lock:
        candidates = [name for name in host.healthy if name != builder and host._vendor(name) != builder_vendor
                      and name not in host.down]
        reviewer = next((name for name in candidates
                         if float(host.quota_resets.get(name, {}).get("reset_at", 0) or 0) <= time.time()), None)
    if not reviewer:
        host.say(f"{BADGE_WARN} {task.id}: no available different-vendor agent for red-team tests; continuing without them")
        return
    if not host._reserve_call():
        host.say(f"{BADGE_WARN} {task.id}: session budget reached; skipping red-team tests")
        return
    prompt = build_red_team_prompt(task, workspace)
    spec = host.specs[reviewer]
    with host.lock:
        attempt_no = len(task.attempts) + 1
    run = ag.run_agent(spec, prompt, "edit", str(workspace), timeout=host.cfg.task_timeout_min * 60,
                       log_path=host.logs / f"{task.id}-red-team-{reviewer}-{attempt_no}.md",
                       on_line=on_line,
                       meta={"kind": "task", "run_dir": str(host.dir), "task_id": task.id})
    with host.lock:
        task.attempts.append({"agent": reviewer, "role": "red_team", "result": "tests generated" if run.ok else
                              "tests unavailable: " + run.failure_reason(), "duration_sec": round(run.duration, 1),
                              "at": datetime.datetime.now().isoformat(timespec="seconds")})
    if run.ok:
        host.say(f"{BADGE_INFO} {task.id}: {reviewer} added independent red-team tests")
    else:
        host.say(f"{BADGE_WARN} {task.id}: red-team test pass unavailable ({run.failure_reason()})")


def run_verify_cmd(host, t: Task, cwd: Optional[Path] = None) -> Optional[Tuple[int, str, str]]:
    """Run a task's verification command safely and return (code, tail, missing_explanation)."""
    if not t.verify:
        return None
    # checked again here: state.json could have been edited after planning
    from omnicli import settings as _settings
    from omnicli.safecmd import run_verify_command, verify_allowed
    run_dir = Path(cwd or host.dir)
    ok, why = verify_allowed(t.verify, _settings.get("verify_policy"), project_dir=run_dir)
    if not ok:
        host.say(f"{BADGE_WARN} {t.id}: not running check `{t.verify}`: it {why}")
        return None
    try:
        # strict: checked argvs run WITHOUT a shell under OS sandboxing (macOS sandbox-exec / Linux bwrap)
        code, out = run_verify_command(t.verify, run_dir, env=ag.agent_env({"_isolate_env": True}), timeout=600,
                                       policy=_settings.get("verify_policy"),
                                       sandbox=bool(_settings.get("verify_sandbox")))
        out = out.strip()
        return code, out[-3000:], missing_dependency(code, out, run_dir)
    except Exception as ex:
        return 1, f"could not run verify command: {ex}", ""


def workflow_issues_for(host, commands, workspace) -> Dict[str, str]:
    """Re-run workflow checks cleanly and map failing command -> explanation."""
    issues = {}
    for command in dict.fromkeys(commands):
        check = Task(id="workflow", title="", assignee="", instructions="", verify=command)
        problem = workflows.check_problem(command, host.run_verify(check, workspace))
        if problem:
            issues[command] = problem
    return issues


def deps_done(tasks: List[Task], t: Task) -> bool:
    """True when all declared dependencies of task `t` have status `done`."""
    status = {x.id: x.status for x in tasks}
    return all(status.get(d) == "done" for d in t.depends_on)


def skip_blocked(host) -> None:
    """Mark pending tasks whose upstream dependency failed or skipped as skipped."""
    changed = True
    while changed:
        changed = False
        status = {x.id: x.status for x in host.tasks}
        for t in host.tasks:
            if t.status == "pending" and any(status.get(d) in ("failed", "skipped") for d in t.depends_on):
                t.status = "skipped"
                t.review_note = "skipped because a task it depends on did not finish"
                host.say(f"{BADGE_WARN} {t.id} skipped (depends on a task that did not finish)")
                changed = True


def can_start(t: Task, running: List[Task]) -> bool:
    """True when task `t` has disjoint `owns` paths from all currently running tasks."""
    if not running:
        return True
    if not t.owns:
        return False
    for r in running:
        if not r.owns or paths_overlap(t.owns, r.owns):
            return False
    return True


def record_task_outcome(host, task: Task) -> None:
    """Append finalized task outcome metrics to the skill ledger once."""
    if task.outcome_recorded or task.status not in ("done", "failed") or not task.attempts:
        return
    revisions = sum(1 for attempt in task.attempts
                    if attempt.get("result") in ("revise", "user requested revision"))
    regressions = sum(
        len(attempt.get("workflow_regressions") or [])
        for attempt in task.attempts
        if isinstance(attempt.get("workflow_regressions"), (list, tuple, set))
    )
    agent = task.agent_used or next((attempt.get("agent") for attempt in reversed(task.attempts)
                                     if attempt.get("agent")), task.assignee)
    ledger.record_task_outcome({
        "ts": time.time(), "run_dir": str(host.dir), "task_id": task.id, "round": task.round,
        "category": task.category, "agent": agent, "status": task.status,
        "approved_first_try": task.status == "done" and revisions == 0,
        "revisions": revisions, "workflow_regressions": regressions,
        "duration_sec": round(task.duration_sec, 1),
    })
    task.outcome_recorded = True


def heartbeat(host) -> None:
    """Emit periodic progress heartbeats for quiet long-running tasks."""
    now = time.time()
    with host.lock:
        for tid, r in host.running.items():
            if now - r["last_out"] >= 60 and now - r["last_beat"] >= 60:
                r["last_beat"] = now
                mins, secs = divmod(int(now - r["start"]), 60)
                host.say(c_dim(f"  ... {tid} · {r['agent']} still working ({mins}m{secs:02d}s)"))


def execute_task_safe(host, t: Task) -> None:
    """Run one task inside exception/outcome/state-saving guards."""
    try:
        host._run_task(t)
    except Exception as ex:  # a bug in one task must not kill the whole team
        with host.lock:
            t.status = "failed"
            t.review_note = f"orchestrator error: {ex}"
            host.say(f"{BADGE_FAILED} {t.id}: orchestrator error: {ex}")
    finally:
        with host.lock:
            host._record_task_outcome(t)
            host.running.pop(t.id, None)
            host.save_state()


def execute_pool(host) -> None:
    """Schedule and wait on dependency-ordered tasks across the worker thread pool."""
    jobs = max(1, int(host.cfg.jobs))
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=jobs)
    futures: Dict[concurrent.futures.Future, Task] = {}
    try:
        while True:
            with host.lock:
                host._skip_blocked()
                running = [t for t in host.tasks if t.status == "running"]
                for t in [x for x in host.tasks if x.status == "pending" and host._deps_done(x)]:
                    if len(futures) >= jobs:
                        break
                    reason = host._budget_hit()
                    if reason:  # start nothing new; running tasks finish
                        host.budget_reason = host.budget_reason or reason
                        break
                    if not host._can_start(t, running):
                        if not t.owns:
                            break  # an exclusive task waits for the floor; don't starve it
                        continue
                    t.status = "running"
                    running.append(t)
                    futures[pool.submit(host._run_task_safe, t)] = t
                host.save_state()
            if not futures:
                break
            done, _ = concurrent.futures.wait(list(futures), timeout=30,
                                              return_when=concurrent.futures.FIRST_COMPLETED)
            for f in done:
                futures.pop(f, None)
            host._heartbeat()
        with host.lock:
            for t in host.tasks:
                if t.status == "pending" and not host.budget_reason:  # budget-paused tasks stay resumable
                    t.status = "skipped"
                    t.review_note = "could not be scheduled (unresolved dependencies)"
            host.save_state()
    except KeyboardInterrupt:
        # stop agents first so worker threads return instead of reviewing half-done work
        host.stopping = True
        ag.kill_all()
        raise
    finally:
        pool.shutdown(wait=not host.stopping)


def _apply_user_preview(host, t: Task, agent: str, files: List[str], changes: str,
                        attempt: Dict, verify: Optional[Tuple[int, str, str]],
                        revision: int, start: float) -> Tuple[str, int, str]:
    """Handle human task-preview decision; returns (action, next_revision, next_feedback)."""
    decision, user_note = host.approve_task_preview(t, agent, files, changes)
    if decision == "revise":
        attempt.update({"result": "user requested revision", "feedback": user_note,
                        "files_changed": len(files), "verify_exit": verify[0] if verify else None})
        with host.lock:
            t.attempts.append(attempt)
        if revision < host.cfg.retries:
            next_rev = revision + 1
            host.say(f"{BADGE_WARN} {t.id}: user requested changes -> {first_line(user_note, 200)}")
            return "continue", next_rev, user_note
        with host.lock:
            t.status = "failed"
            t.review_note = "user requested revision but no retries remain: " + user_note
            t.duration_sec = time.time() - start
        return "return", revision, user_note
    if decision == "reject":
        attempt.update({"result": "rejected by user", "feedback": user_note,
                        "files_changed": len(files), "verify_exit": verify[0] if verify else None})
        with host.lock:
            t.attempts.append(attempt)
            t.status = "failed"
            t.review_note = user_note
            t.duration_sec = time.time() - start
        return "return", revision, user_note
    return "proceed", revision, ""


def execute_task(host, t: Task) -> None:
    """Execute one task through worker runs, red-team, verification, review, and checkpointing."""
    start = time.time()
    workspace = host._task_workspace(t)
    with host.lock:
        finished = [task for task in host.tasks if task.status in ("done", "failed") and task.id != t.id]
    linked_checks = workflows.interaction_commands(host.workflows, finished)
    previous = [cmd for cmd in linked_checks if cmd != t.verify]
    if t.passing_workflow_checks is None:
        issues = host.workflow_issues(previous, workspace)
        with host.lock:
            t.passing_workflow_checks = [cmd for cmd in previous if cmd not in issues]
        if previous:
            host.save_state()
    interaction = t.verify in linked_checks or bool(workflows.interaction_commands(host.workflows, [t]))
    tried: List[str] = []
    agent = "human" if t.assignee == "human" and host.cfg.human_worker else (
        t.assignee if host._usable(t.assignee) else host._pick_worker(exclude=[], category=t.category))
    if agent and agent != t.assignee:
        host.say(f"{BADGE_WARN} {t.id}: {t.assignee} unavailable, giving it to {agent}")
    revision, feedback = 0, ""
    if t.attempts and t.attempts[-1].get("result") == "revise" and "workflow_regressions" in t.attempts[-1]:
        last = t.attempts[-1]
        revision, feedback = last.get("revision", 0) + 1, last["feedback"]
        if agent != "human":
            previous_builders = [a["agent"] for a in t.attempts if a.get("result") == "revise"]
            agent = host._pick_worker(exclude=previous_builders + ["human"], category=t.category) or agent
    before_dirty = host._dirty_fingerprint(workspace) if host.git and t.owns else None

    while True:
        if host.stopping:
            return
        if agent is None:
            with host.lock:
                host.running.pop(t.id, None)
            agent = host._wait_for_worker(exclude=tried, category=t.category)
            if agent and agent not in tried:
                host.say(f"{BADGE_INFO} {t.id} resumed with {c_cyan(agent)} after its quota reset")
                continue
            with host.lock:
                t.status = "failed"
                t.review_note = "no worker could complete this task"
                t.duration_sec = time.time() - start
            host.say(f"{BADGE_FAILED} {t.id}: no worker left to try")
            return

        if agent != "human" and not host._reserve_call():
            with host.lock:
                t.status = "pending"
            host.say(f"{BADGE_WARN} {t.id} paused: budget reached ({host.budget_reason})")
            return

        spec = host.specs.get(agent, {})
        label = f"{t.id}·{agent}"
        with host.lock:
            host.running[t.id] = {"agent": agent, "start": time.time(), "last_out": time.time(), "last_beat": 0.0}
        kind = f"revision {revision}" if revision else "start"
        host.say(f"\n{c_bold(c_yellow('▶'))} {c_bold(t.id)} {c_cyan(agent)} {kind}: {c_bold(t.title)}")

        prompt = build_worker_prompt(
            t, host.goal, workspace, spec.get("name", agent), host.lead, host.tasks,
            feedback=feedback, revision=revision,
            previous_agents=[a for a in tried if a != agent],
            extra_dirs=spec.get("_add_dirs") or None,
            team_memory=ledger.read_team_memory(t.category, project=str(host.dir)),
            model=spec.get("_model", ""), effort=spec.get("_effort", ""),
            protected_paths=host.protected_paths, plan_summary=host.plan_summary,
            user_workflows=host.workflows,
        )

        def on_line(line: str, _label=label, _tid=t.id):
            with host.lock:
                if _tid in host.running:
                    host.running[_tid]["last_out"] = time.time()
            if line.strip() and host.cfg.stream_output:
                host.say(f"  {c_dim('[' + _label + ']')} {line}")

        if agent == "human":
            host.say("\n" + prompt + "\n")
            host.say(f"{c_bold('Your task workspace:')} {workspace}")
            host.say("Make the changes in that directory, then return here and type 'done'. Type 'skip' to reassign it.")
            try:
                answer = host.input_fn(c_bold(c_yellow("Your task is ready [done/skip]: "))).strip().lower()
            except (KeyboardInterrupt, EOFError):
                answer = "skip"
            if answer not in ("done", "d", "yes", "y"):
                run = ag.AgentRun(agent, 1, "", "", time.time() - start, error="human task skipped")
            else:
                run = ag.AgentRun(agent, 0, "Completed by the user.", "", time.time() - start)
        else:
            run = ag.run_agent(
                spec, prompt, "edit", str(workspace), timeout=host.cfg.task_timeout_min * 60,
                log_path=host.logs / f"{t.id}-{agent}-{len(t.attempts) + 1}.md", on_line=on_line,
                meta={"kind": "task", "run_dir": str(host.dir), "task_id": t.id},
            )
        if host.stopping:
            return
        if run.ok and agent != "human":
            host._run_red_team(t, agent, workspace, on_line)
            if host.stopping:
                return
        attempt = {"agent": agent, "revision": revision, "exit_code": run.exit_code,
                   "duration_sec": round(run.duration, 1), "at": datetime.datetime.now().isoformat(timespec="seconds")}

        if not run.ok:
            attempt["result"] = f"agent error: {run.failure_reason()}"
            with host.lock:
                t.attempts.append(attempt)
            host.say(f"{BADGE_FAILED} {t.id} · {agent}: {run.failure_reason()}")
            if run.quota_problem and run.quota_reset_at:
                host._mark_quota_capped(agent, run.failure_reason(), run.quota_reset_at)
            elif run.auth_problem or run.quota_problem or run.error:
                host._mark_down(agent, run.failure_reason())
            tried.append(agent)
            agent = host._pick_worker(exclude=tried, category=t.category)
            if agent:
                host.say(f"{BADGE_INFO} {t.id} reassigned to {c_cyan(agent)}")
            continue

        summary = extract_summary(run.output)
        verify = host.run_verify(t, workspace)
        if verify is not None and verify[2]:
            host.say(f"  {BADGE_WARN} verify `{t.verify}` could not run here: {verify[2]}")
        elif verify is not None:
            badge = BADGE_SUCCESS if verify[0] == 0 else BADGE_FAILED
            host.say(f"  {badge} verify `{t.verify}` -> exit {verify[0]}")

        scope = t.owns or None
        if workspace == host.dir:
            files, changes = host.collect_changes(scope)
        else:
            files, changes, _patch = host._collect_workspace_changes(workspace, scope)
        outside = host._out_of_scope_changes(t, before_dirty, root=workspace)
        if outside:
            changes = (changes + "\n\n" if changes else "") + (
                "WARNING: the worker ALSO changed these files OUTSIDE this task's scope. They are not in the "
                "diff above and will not be checkpointed; the task cannot be approved until they are undone:\n"
                + "\n".join("- " + path for path in outside[:50]))

        issues = host.workflow_issues(previous, workspace)
        with host.lock:
            prev_passing = list(t.passing_workflow_checks or [])
            regressions = {cmd: reason for cmd, reason in issues.items() if cmd in prev_passing}
            t.passing_workflow_checks = [cmd for cmd in previous if cmd not in issues or cmd in regressions]
        behavior_problem = workflows.check_problem(t.verify, verify) if interaction else ""
        if regressions or behavior_problem:
            details = ["Previously passed `{}`, now {}.".format(cmd, reason)
                       for cmd, reason in regressions.items()]
            if behavior_problem:
                details.append("Task check `{}`: {}.".format(t.verify, behavior_problem))
            attempt["workflow_regressions"] = list(regressions)
            verdict = {"verdict": "revise", "summary": first_line(summary),
                       "feedback": "Repair the implementation and keep the acceptance checks intact.\n"
                                   + "\n".join(details)}
        elif verify is None and t.verify:
            verdict = {"verdict": "revise", "summary": first_line(summary),
                       "feedback": f"Verification command `{t.verify}` could not run (`verify_policy` or missing target file/module). "
                                   "Ensure the test target exists in the workspace."}
        elif not verify_passed(verify):
            verdict = {"verdict": "revise", "summary": first_line(summary),
                       "feedback": f"Repair the behavior behind `{t.verify}` (exit {verify[0]}). "
                                   f"Keep the acceptance check intact and rerun it.\n{verify[1]}"}
        elif host.cfg.review:
            host.say(f"  {c_dim('lead ' + host.lead + ' reviewing ' + t.id + '...')}")
            verdict = host.ask_lead("review", build_review_prompt(
                t, host.goal, agent, summary, changes, verify, revision, host.cfg.retries), "verdict",
                exclude_vendor=host._vendor(agent) if host.cfg.cross_vendor_review else None, workspace=workspace)
            if host.stopping:
                return
            if verdict is None:
                ok = bool(verify and verify[0] == 0 and not host.cfg.cross_vendor_review)
                if host.budget_reason and not ok:
                    attempt.update({"result": "paused: budget reached before review", "files_changed": len(files),
                                    "verify_exit": verify[0] if verify else None})
                    with host.lock:
                        t.attempts.append(attempt)
                        t.status = "pending"
                    host.say(f"{BADGE_WARN} {t.id} paused: budget reached before its review ({host.budget_reason})")
                    return
                verdict = {"verdict": "approve" if ok else "revise",
                           "feedback": "" if ok else "Review unavailable and no sufficient independent verification.",
                           "summary": first_line(summary)}
                why = "budget reached" if host.budget_reason else "lead review unavailable"
                host.say(f"{BADGE_WARN} {why} for {t.id}; using the verify result instead")
                if host.budget_reason and ok:
                    with host.lock:
                        t.review_note = "not reviewed by the lead (budget reached); accepted on its verify result"
        else:
            verdict = {"verdict": "approve", "feedback": "", "summary": first_line(summary)}

        approved = str(verdict.get("verdict", "")).strip().lower() == "approve"
        feedback = str(verdict.get("feedback") or "").strip()
        if outside:
            shown = ", ".join(outside[:5]) + (" ..." if len(outside) > 5 else "")
            host.say(f"{BADGE_WARN} {t.id} changed {len(outside)} file(s) outside its scope ({shown}); "
                     "it cannot be approved until they are undone")
            approved = False
            feedback = ("Undo your changes to files outside this task's scope: " + ", ".join(outside[:20])
                        + ". Only edit: " + ", ".join(t.owns) + "." + (" " + feedback if feedback else ""))
        if approved and host.cfg.approve_tasks:
            action, revision, user_feedback = _apply_user_preview(
                host, t, agent, files, changes, attempt, verify, revision, start)
            if action == "continue":
                feedback = user_feedback
                continue
            if action == "return":
                return

        attempt.update({"result": "approved" if approved else "revise", "feedback": feedback,
                        "files_changed": len(files), "verify_exit": verify[0] if verify else None})
        if not approved and feedback:
            ledger.record_team_lesson(feedback, category=t.category, source=t.id, project=str(host.dir))
        with host.lock:
            t.attempts.append(attempt)

        if host.stopping:
            return
        if approved or revision >= host.cfg.retries:
            with host.lock:
                t.agent_used = agent
                t.summary = str(verdict.get("summary") or "") + ("\n" + summary if summary else "")
                if not approved:
                    t.status = "failed"
                    t.review_note = f"Acceptance still unmet after {revision + 1} attempt(s): " + (
                        feedback or "acceptance criteria remain unmet")
                    if outside:
                        t.review_note += (" | NOT reviewed or checkpointed, still in your project (inspect with "
                                          "`git diff` / `git status`): " + ", ".join(outside[:20]))
                t.duration_sec = time.time() - start
            if approved:
                if host.stopping:
                    return
                if workspace != host.dir:
                    commit_sha = host._checkpoint_workspace(t, workspace, scope)
                else:
                    commit_sha = host.checkpoint(t, scope)
                with host.lock:
                    t.commit = commit_sha
                    if host.stopping:
                        return
                    t.status = "done"
                if workspace != host.dir:
                    host._remove_task_workspace(t)
                extra = c_dim(f" ({t.review_note})") if t.review_note else ""
                host.say(f"{BADGE_SUCCESS} {c_bold(t.id)} {t.title} - by {c_cyan(agent)}"
                         f"{c_dim(' @' + commit_sha) if commit_sha else ''}{extra}")
            else:
                if workspace == host.dir:
                    commit_sha = host.checkpoint(t, scope, "[needs work]")
                    with host.lock:
                        t.commit = commit_sha
                host.say(f"{BADGE_FAILED} {c_bold(t.id)} {t.title}: {t.review_note}")
            return

        revision += 1
        if agent != "human" and (regressions or behavior_problem):
            previous_builders = [a["agent"] for a in t.attempts if a.get("result") == "revise"]
            alternate = host._pick_worker(exclude=tried + previous_builders + ["human"], category=t.category)
            if alternate:
                host.say(f"{BADGE_INFO} {t.id}: giving the failed checks to {c_cyan(alternate)} for revision")
                agent = alternate
        host.say(f"{BADGE_WARN} {t.id}: revision needed -> {first_line(feedback, 200)}")
