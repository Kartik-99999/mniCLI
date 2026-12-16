"""Prompt builders and Markdown report formatting for Team Conductor."""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional, Tuple

from omnicli import workflows
from omnicli.conductor_tasks import (
    SUMMARY_MARKER,
    Task,
    first_line,
    list_tree,
)


def _workers_block(specs: Dict[str, Dict], workers: List[str]) -> str:
    rows = []
    for w in workers:
        spec = specs[w]
        row = f"- {w}: {spec.get('name', w)} - strengths: {spec.get('strengths', 'general coding')}"
        row += f"; worker model: {spec.get('_model') or 'CLI default'}"
        row += f"; worker effort: {spec.get('_effort') or 'CLI default'}"
        if spec.get("_lead_model"):
            row += "; lead model: " + ("CLI default" if spec["_lead_model"] == "default" else spec["_lead_model"])
        rows.append(row)
    return "\n".join(rows)


TASK_JSON_SHAPE = (
    '{"id": "t1", "title": "short title", "assignee": "<worker id>", '
    '"instructions": "detailed, self-contained instructions", "depends_on": [], '
    '"owns": ["relative/path/or/dir"], "category": "frontend|backend|tests|docs|devops|design|other", '
    '"acceptance": "how to tell it is done", "verify": ""}'
)


def build_plan_prompt(goal: str, project_dir: Path, specs: Dict[str, Dict], workers: List[str],
                      tools: List[str], max_tasks: int, missing: Optional[List[str]] = None,
                      skill_recommendations: Optional[Dict[str, Dict]] = None,
                      protected_paths: Optional[List[str]] = None) -> str:
    """Build the lead-engineer planning prompt."""
    skill_rows = []
    for category, row in sorted((skill_recommendations or {}).items()):
        first = int(row.get("first_try", 0))
        count = int(row.get("tasks", 0))
        minutes = float(row.get("avg_seconds", 0)) / 60
        evidence = row.get("evidence_score")
        regressions = int(row.get("regressions", 0) or 0)
        extra = ""
        if evidence is not None:
            extra += ", evidence {:.2f}".format(float(evidence))
        if regressions:
            extra += ", {} regressions".format(regressions)
        skill_rows.append("- {}: {} {}/{} approved first try; average {:.1f} revisions, {:.1f} min{}".format(
            category, row.get("agent", ""), first, count, float(row.get("avg_revisions", 0)), minutes, extra))
    performance = "\n".join(skill_rows) or "(not enough completed task history yet)"
    protected = list(protected_paths or [])
    protected_lines = ["- " + path for path in protected[:120]]
    if len(protected) > 120:
        protected_lines.append("- ... and {} more paths (all remain protected)".format(len(protected) - 120))
    return f"""[OmniCLI team - planning]
You are the LEAD ENGINEER of a team of AI coding agents. Each agent is a separate command-line tool on this computer.
Right now your only job is to break the project goal into tasks and assign each task to a worker.
Do NOT write code and do NOT modify any files in this step.

PROJECT GOAL:
{goal}

PROJECT DIRECTORY: {project_dir}
Current contents:
{list_tree(project_dir)}

CHANGED FILES OWNED BY THE USER OR OTHER ACTIVE AGENTS:
{chr(10).join(protected_lines) or '(none detected)'}

WORKERS (assign every task to one of these ids):
{_workers_block(specs, workers)}

Tools installed on this machine: {", ".join(tools) or "unknown"}
NOT installed: {", ".join(missing or []) or "(nothing notable)"}
Workers run sandboxed and usually cannot install packages, so verify commands must only use installed tools.

{workflows.editor_reference(goal)}

LOCAL SKILL HISTORY (aggregate outcomes only; use as a routing hint, not a guarantee):
{performance}

RULES:
- Research the existing product through its entry points, tests, and relevant docs. In the summary give workers
  the paths, interface decisions, and constraints they will need. For unfamiliar or version-sensitive APIs,
  use primary docs if accessible and identify assumptions that need a local experiment.
- Record the main user workflows before splitting the implementation. For each, describe the user's action,
  the resulting state, and what must still work after the next action or reload. Assign a behavior test to a
  task and reference its id in check_task. For independently shipped features, use focused checks so a later
  change can be tested against each finished feature. Workflows may share an integration suite. For inspectable
  deliverables such as documentation, set kind to inspection and describe what the reviewer must inspect.
  For interactive user journeys set kind to interaction. If execution is unavailable, leave check_task empty
  and report that journey as unverified.
  For interactive apps, inspect the project's test dependencies and available browser tooling. Plan an
  interaction through the public UI and assert the changed state. Vary the test data or operation order.
  A file-existence check, build success, or screenshot alone cannot demonstrate an interaction.
- Read the relevant entry points and existing tests before naming interfaces or proposing new files.
  Use the fewest tasks needed, at most {max_tasks}. A focused change can be one task including its checks.
- Translate the user's requested outcome into concrete, user-visible behaviors. Give every task specific acceptance
  criteria that describe what a person can do and observe, not just which files should exist. For broad product goals,
  cover the main workflows from start to finish and reserve time for integration and usability fixes.
- For user-facing applications, treat visual quality as part of completion: specify a coherent layout, hierarchy,
  typography, spacing, responsive behavior, accessible controls, and intentional empty/error states. Do not accept a
  bare canvas or a row of inert controls as a finished product.
- Do not silently shrink the goal into a toy demo. Avoid placeholder screens, controls with no working action, and
  claims that a feature is complete when only its simplest slice exists. If the full request cannot fit the task or
  round limits, state the reduced scope and leave the missing requirements for final follow-up work.
- Instructions must be self-contained: a worker sees only the goal, its own task and one-line summaries of finished tasks.
  Name concrete files, functions, endpoints, data shapes and conventions so separate workers' pieces fit together.
- Match tasks to worker strengths and spread the work across workers.
- Set category to one of frontend, backend, tests, docs, devops, design, other. Prefer a worker with strong history
  in that category when the local history has at least 3 tasks; use the listed evidence to explain close choices.
- depends_on: ids of tasks that must finish first.
- owns: the files/directories the task will create or modify (relative paths). Tasks that could run at the same time
  must not share paths (give independent tasks explicit, disjoint `owns` paths so they run in parallel). Use [] only if the task touches many places - it will then run alone.
- Treat the changed files listed above as protected work from the user or another active agent. Do not include
  those paths or their parent directories in task ownership, and do not edit them. If the goal depends on one,
  call out the coordination need and leave that work unassigned until it is no longer protected.
- While any protected paths are listed, every task must have explicit, narrow `owns` paths. A whole-project
  `owns: []` task is rejected because it cannot be kept away from another active agent's files.
- verify: optional command that exits 0 only when the task is done correctly, using installed tools
  (e.g. "python3 -m unittest -v test_app" or "npm test"). Use "" when no automated check makes sense.
  It runs on the user's machine, so it MUST be a plain test invocation: a test/build tool or read-only
  check (test, grep, diff), joined only with && or ||, piping only into grep/head/tail/wc. No inline code
  (no python -c / node -e - put checks in a test file), no $ or $(...), no ;, no {...} groups, no
  redirects except >/dev/null, no paths outside the project, no glob patterns like *.py (commands run
  without a shell, so nothing is expanded), no installs, servers, network or deletes.
  Commands that break these rules are dropped and the task gets no automated check.
- If the goal asks for a tool that is NOT installed (e.g. pytest), still deliver what was asked, but make it runnable
  with what IS installed - e.g. write tests as unittest.TestCase classes (pytest runs those too) and verify with
  `python3 -m unittest` - and mention the missing tool in the README's setup section.
- Include the checks that demonstrate the change. Document new setup or usage where users already look for it.

Reply with ONLY a JSON object (no prose) of this shape:
{{"project_name": "kebab-case-name", "summary": "one paragraph describing the approach and architecture",
  "workflows": [{{"scenario": "action and observable result", "kind": "interaction", "check_task": "t1"}}],
  "tasks": [{TASK_JSON_SHAPE}]}}
"""


def build_worker_prompt(task: Task, goal: str, project_dir: Path, agent_name: str, lead: str,
                        all_tasks: List[Task], feedback: str = "", revision: int = 0,
                        previous_agents: Optional[List[str]] = None,
                        extra_dirs: Optional[List[str]] = None,
                        team_memory: Optional[List[Dict]] = None,
                        model: str = "", effort: str = "",
                        protected_paths: Optional[List[str]] = None, plan_summary: str = "",
                        user_workflows: Optional[List[Dict]] = None) -> str:
    """Build the isolated task assignment prompt for a worker agent."""
    board = []
    for t in all_tasks:
        if t.id == task.id:
            board.append(f"- {t.id} [YOU] {t.title}")
        elif t.status == "done":
            board.append(f"- {t.id} [done by {t.agent_used or t.assignee}] {t.title} - {first_line(t.summary)}")
        else:
            board.append(f"- {t.id} [{t.status}, {t.assignee}] {t.title}")
    owns = ", ".join(task.owns) if task.owns else "(whole project - no other OmniCLI task runs alongside you)"
    parts = [
        "[OmniCLI team - task assignment]",
        f"You are {agent_name}, a member of an AI engineering team coordinated by OmniCLI. "
        f"The lead engineer ({lead}) assigned you a task. Do the work now by creating and editing real files.",
        "",
        "OVERALL PROJECT GOAL:",
        goal,
        "",
        "TEAM BOARD (context only - do just YOUR task):",
        "\n".join(board),
        "",
        f"YOUR TASK ({task.id}): {task.title}",
        task.instructions,
        "",
        f"Acceptance criteria: {task.acceptance or 'the instructions above are fully implemented and working'}",
        f"Files/dirs you own: {owns}",
    ]
    reference = workflows.editor_reference(goal)
    if reference:
        parts += ["", reference]
    if plan_summary:
        parts += ["", "SHARED IMPLEMENTATION DECISIONS:", plan_summary]
    if user_workflows:
        parts += ["", "USER WORKFLOWS (implement your assigned part):", workflows.describe(user_workflows),
                  "If your task owns a workflow check, exercise it through the public entry point. Assert the "
                  "observable result after the action. A smoke test that only opens a page cannot demonstrate editing."]
    if protected_paths:
        parts += ["", "PROTECTED FILES already being edited by the user or another active agent:",
                  "Do not modify these paths or any parent directory that contains them:",
                  *["- " + path for path in protected_paths]]
    if model or effort:
        parts.append(f"Runtime selection: model {model or 'CLI default'}; reasoning effort {effort or 'CLI default'}.")
    if task.owns:
        parts.append("Other agents may be editing other paths at the same time - avoid editing files outside yours unless strictly necessary.")
    if task.verify:
        parts.append(f"After you finish, the lead will run this check, which must pass: {task.verify}")
        parts.append("Run this check yourself before finishing so any errors are fixed before review.")
    if previous_agents:
        parts += ["", f"NOTE: {', '.join(previous_agents)} attempted this task before you and did not finish. "
                      "Inspect the project, keep whatever partial work is good, and complete the task."]
    if feedback:
        parts += ["", f"REVISION #{revision}: the lead reviewed the previous attempt and requested these changes:", feedback]
    lessons = [str(row.get("lesson", "")).strip() for row in (team_memory or []) if row.get("lesson")]
    if lessons:
        parts += ["", "TEAM MEMORY (short lessons from previous runs; apply when relevant):"]
        parts.extend("- " + lesson for lesson in lessons[:5])
    parts += [
        "",
        "RULES:",
        f"- Work only inside {project_dir}." if not extra_dirs else
        f"- Work only inside {project_dir} and these extra directories you were given access to: {', '.join(extra_dirs)}.",
        "- Trace the existing entry point and its callers before editing. Exercise the changed behavior and report "
        "which checks ran, their results, and any checks you could not run.",
        "- Implement the requested behavior, not a visual placeholder or a control that only looks interactive. "
        "If any acceptance criterion cannot be completed, say exactly what remains unfinished.",
        "- For user-facing UI, deliver a cohesive, finished screen: intentional hierarchy and spacing, responsive "
        "layout, readable type, accessible focus/labels, meaningful empty states, and working controls. A blank "
        "canvas is complete only when that is the intended state and the next action is clear.",
        "- Do not run git commit/push - OmniCLI checkpoints the work itself. Do not start servers that keep running.",
        "- Never install anything outside the project: no `pip install` into the system or user Python (no --user, no sudo),"
        " no `npm -g`, no brew. Project-local installs are fine (a .venv inside the project, `npm install` in the project)."
        " If a tool you need is missing, say so in your summary instead of installing it globally.",
        f"- When finished, end your reply with a line '{SUMMARY_MARKER}' followed by 3-8 short bullets: what you built or "
        "changed, files touched, how to run/test it, and anything left unfinished.",
    ]
    return "\n".join(parts)


def build_review_prompt(task: Task, goal: str, agent: str, summary: str, changes: str,
                        verify: Optional[Tuple[int, str, str]], revision: int, max_revisions: int) -> str:
    """Build the read-only task review prompt for the lead engineer."""
    if verify is None:
        vblock = "No automated check for this task."
    else:
        code, out, missing = verify
        if missing:
            vblock = (f"`{task.verify}` could not run on this machine: {missing}. This is an environment limitation, not "
                      f"the worker's fault - judge the work by reading the code, and do not ask the worker to install packages.")
        else:
            vblock = f"`{task.verify}` exited with code {code} ({'PASS' if code == 0 else 'FAIL'}). Output tail:\n{out or '(no output)'}"
    last_chance = revision >= max_revisions
    return f"""[OmniCLI team - review]
You are the LEAD ENGINEER. A team member just finished a task you assigned. Review it. Do not modify any files
(you may read files in the project directory to check the work).

PROJECT GOAL:
{goal}

TASK {task.id}: {task.title}  (done by {agent}, attempt {revision + 1})
Instructions given:
{task.instructions}
Acceptance criteria: {task.acceptance or "(see instructions)"}

WORKER'S REPORT:
{summary or "(the worker gave no summary)"}

CHANGES SINCE THE LAST CHECKPOINT:
{changes or "(no file changes detected)"}

VERIFICATION (run by OmniCLI - you are read-only and cannot run commands yourself):
{vblock}

Approve when the task meets its acceptance criteria well enough for the project to move on. Ask for a revision
only for concrete, fixable problems, and say exactly what to change.{" This is the last allowed revision round. Do not approve if acceptance criteria are still missing; OmniCLI will report the task as incomplete." if last_chance else ""}

QUALITY REVIEW:
- Inspect the changed implementation; a worker summary and passing tests are not enough by themselves.
- Check that each claimed feature has a real working path through the product. For user interfaces, look for
  placeholder-only screens, inert controls, missing save/load or error states, and obvious gaps in the requested
  workflow. For libraries and commands, check that the public behavior matches the request and handles ordinary
  edge cases.
- For UI tasks, judge the screen as a whole: visual hierarchy, spacing, typography, responsive layout, accessible
  controls, and meaningful empty states. If a browser or screenshot is available, inspect it; otherwise assess the
  implementation and don't claim visual verification that did not happen.
- Do not approve a feature just because its component, file, or button exists. If a concrete acceptance criterion
  is missing, request a focused revision and name the user-visible behavior that is absent.

Reply with ONLY a JSON object:
{{"verdict": "approve" or "revise", "feedback": "precise instructions for the worker if revise, else empty", "summary": "one line describing what was delivered"}}
"""


def format_checks(checks: List[Tuple[str, Tuple[int, str, str]]]) -> str:
    """Format verification command results for lead final-check prompts."""
    if not checks:
        return "(no automated checks were defined)"
    lines = []
    for cmd, (code, out, missing) in checks:
        if missing:
            lines.append(f"- `{cmd}` -> COULD NOT RUN ({missing})")
        else:
            tail = " | ".join(l.strip() for l in out.strip().splitlines()[-3:] if l.strip())[:300]
            lines.append(f"- `{cmd}` -> {'PASS' if code == 0 else f'FAIL (exit {code})'}" + (f": {tail}" if tail and code else ""))
    return "\n".join(lines)


def build_final_prompt(goal: str, project_dir: Path, tasks: List[Task], workers: List[str],
                       specs: Dict[str, Dict], round_no: int, can_add: bool, max_tasks: int,
                       checks: Optional[List[Tuple[str, Tuple[int, str, str]]]] = None,
                       user_workflows: Optional[List[Dict]] = None) -> str:
    """Build the whole-project integration assessment prompt."""
    rows = []
    for t in tasks:
        note = f" | lead note: {t.review_note}" if t.review_note else ""
        check = f" | check: {t.verify}" if t.verify else ""
        rows.append(f"- {t.id} [{t.status}] ({t.agent_used or t.assignee}) {t.title}: {first_line(t.summary)}{note}{check}")
    followup = (
        f'If something essential is missing or broken, list up to {max_tasks} follow-up tasks in "followup_tasks" using the same '
        f"task shape (workers: {', '.join(workers)}):\n{TASK_JSON_SHAPE}\n"
        if can_add else 'No more work rounds are available, so "followup_tasks" must be [].\n'
    )
    workflow_block = ""
    if user_workflows:
        workflow_block = ("\nAGREED USER WORKFLOWS:\n" + workflows.describe(user_workflows) +
                          "\nFor each W id return a workflow_results entry with status met, unmet, or unverified "
                          "and evidence. Inspect the relevant implementation and what its tests actually assert. "
                          "Cite the observed state change or a specific file and symbol for inspected work. "
                          "Mark an interactive workflow unverified if only appearance was checked. For an unmet "
                          "workflow, identify the first broken step and propose a focused repair. If a workflow "
                          "had no original check, supply check_task with the id of a finished task whose executed "
                          "check exercises it.\n")
    return f"""[OmniCLI team - final check]
You are the LEAD ENGINEER. Round {round_no} of the team's work has finished. Inspect the project directory
(read files; do not modify anything) and decide whether the PROJECT GOAL is complete.

PROJECT GOAL:
{goal}

PROJECT DIRECTORY: {project_dir}
{list_tree(project_dir)}

TASK RESULTS:
{chr(10).join(rows)}

AUTOMATED CHECKS - OmniCLI just re-ran every task's verify command on the current project state.
You are read-only and cannot run commands yourself; treat these results as having been executed:
{format_checks(checks or [])}
{workflow_block}
{workflows.editor_reference(goal)}

COMPLETION BAR:
- Compare the delivered product directly against every capability and workflow in the user's original goal.
  Task statuses, summaries, commits, and passing tests are evidence, but none proves the goal is complete by itself.
- Judge the actual user experience and integration. A screen that renders but has inert or placeholder controls,
  a spreadsheet that only looks like a grid, or a presentation that only shows a title is not a complete editor.
  Name specific missing or shallow behaviors as remaining issues and create follow-up tasks for them when possible.
- Report complete=true only when the requested core workflows work end to end and no required feature is still a
  stub or materially below the requested scope. If the goal was intentionally reduced to an MVP, disclose that
  plainly and report complete=false unless the user asked for an MVP.
- List release-blocking gaps in remaining_issues. Put optional improvements in the summary.
- A failed required verification command or any task that did not finish successfully means the project is not
  complete, even if other checks pass.

WORKERS:
{_workers_block(specs, workers)}

{followup}
Reply with ONLY a JSON object:
{{"complete": true or false, "summary": "what the project now is and does", "how_to_run": "exact commands to install/run/test it",
  "workflow_results": {{"W1": {{"status": "met", "evidence": "specific observation"}}}},
  "remaining_issues": ["..."], "followup_tasks": []}}
"""


def build_red_team_prompt(task: Task, workspace: Path) -> str:
    """Prompt for the independent red-team agent. Its tests must run under the task's existing,
    user-approved verify command - OmniCLI never executes a test command an AI makes up."""
    if task.verify:
        how = (f"OmniCLI will run exactly this command next, and your tests MUST be executed by it:\n"
               f"    {task.verify}\n"
               "Put them where that command finds them (for example, add test cases to a test file it already "
               "runs). Tests that this command does not run are worthless here.")
    else:
        how = ("This task has no automated check command, so put your tests where the project's normal test "
               "command discovers them.")
    return f"""[OmniCLI red-team test assignment]
You are an independent adversarial test engineer. Another agent implemented this task:
{task.title}

Inspect the current project and add focused automated tests that try to expose bugs, edge cases,
security mistakes, and regressions in this implementation. Do not edit or fix implementation files.
Only add or change test files. Do not delete existing tests. Use the project's existing test framework
and conventions. Do not install packages or run destructive commands. Work only inside {workspace}.

{how}

Acceptance criteria: add meaningful tests that fail for plausible defects and pass for correct behavior.
"""


def format_report_markdown(
    project_title: str,
    goal: str,
    project_dir: Path,
    lead: str,
    workers: List[str],
    round_no: int,
    duration_sec: int,
    plan_summary: str,
    final: Dict,
    tasks: List[Task],
    down: Dict[str, str],
    logs_dir: Path,
) -> str:
    """Render `.omnicli/team/REPORT.md` content for a completed or incomplete run."""
    complete = bool(final.get("complete"))
    lines = [
        f"# OmniCLI Team Report - {project_title}",
        "",
        f"- **Goal:** {goal}",
        f"- **Project directory:** `{project_dir}`",
        f"- **Lead:** {lead}   **Workers:** {', '.join(workers)}",
        f"- **Outcome:** {'COMPLETE' if complete else 'INCOMPLETE'} after {round_no} round(s), {duration_sec // 60}m{duration_sec % 60:02d}s",
        "",
    ]
    if plan_summary:
        lines += ["## Approach", plan_summary, ""]
    if final.get("summary"):
        lines += ["## What was built", str(final["summary"]), ""]
    if final.get("how_to_run"):
        lines += ["## How to run", "```", str(final["how_to_run"]), "```", ""]
    lines += ["## Tasks", "", "| Task | Worker | Status | Attempts | Commit | Notes |", "|---|---|---|---|---|---|"]
    for t in tasks:
        note = (t.review_note or first_line(t.summary)).replace("|", "/")[:120]
        lines.append(f"| {t.id} {t.title.replace('|', '/')} | {t.agent_used or t.assignee} | {t.status} | "
                     f"{len(t.attempts)} | {t.commit or '-'} | {note} |")
    if isinstance(final.get("workflow_results"), list) and final["workflow_results"]:
        lines += ["", "## User workflows", ""]
        for row in final["workflow_results"]:
            line = "- **{status}** · {scenario} — {evidence}".format(**row)
            if row["verify"]:
                line += " (check: `{}`)".format(row["verify"])
            lines.append(line)
    issues = final.get("remaining_issues") or []
    if issues:
        lines += ["", "## Remaining issues"] + [f"- {i}" for i in issues]
    if down:
        lines += ["", "## Agents that dropped out"] + [f"- {k}: {v}" for k, v in down.items()]
    lines += ["", f"Full prompts and agent output: `{logs_dir}`", ""]
    return "\n".join(lines)
