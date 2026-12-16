"""
Pipeline Execution and Orchestration Engine for OmniCLI.
Runs multi-CLI steps in order, passing context, streaming outputs,
and managing fallbacks and error handling.
"""

import os
import secrets
import shlex
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from omnicli import dag, paths, runtime_proc, security
from omnicli.context import ExecutionContext
from omnicli.models import Pipeline, PipelineResult, Step, StepResult
from omnicli.scanner import CliScanner
from omnicli.ui import (
    BADGE_FAILED,
    BADGE_RUNNING,
    BADGE_SKIP,
    BADGE_SUCCESS,
    BADGE_WARN,
    c_bold,
    c_cyan,
    c_dim,
    c_green,
    c_magenta,
    c_red,
    c_yellow,
    print_panel,
    print_step_command,
    print_step_header,
    print_step_output_line,
    print_table,
)


class ExecutionEngine:
    """Orchestrates and executes multi-CLI pipelines."""

    def __init__(
        self,
        scanner: Optional[CliScanner] = None,
        verbose: bool = True,
        on_step_start: Optional[Callable[[Step, int, int], None]] = None,
        on_step_finish: Optional[Callable[[StepResult], None]] = None,
    ):
        self.scanner = scanner or CliScanner()
        self.verbose = verbose
        self.on_step_start = on_step_start
        self.on_step_finish = on_step_finish
        self._print_lock = threading.Lock()

    def validate_pipeline(self, pipeline: Pipeline) -> Tuple[bool, List[str]]:
        """Pre-flight check: validates DAG structure and verifies required CLIs exist."""
        errors: List[str] = []
        try:
            dag.validate_and_build(pipeline.steps)
        except dag.DAGError as ex:
            errors.append(str(ex))

        for step in pipeline.steps:
            cli = step.cli.strip().split()[0] if step.cli else ""
            if not cli:
                parts = shlex.split(step.command) if step.command else []
                cli = parts[0] if parts else ""

            if not cli:
                errors.append(f"Step '{step.id}' has no CLI binary or command specified.")
                continue

            if cli.startswith(".") or "/" in cli:
                continue

            if not self.scanner.is_available(cli):
                alt = self.scanner.find_alternative(cli)
                if alt:
                    if self.verbose:
                        with self._print_lock:
                            print(f"  {BADGE_WARN} CLI '{cli}' not found, will attempt alternative '{alt}' for step '{step.id}'")
                elif not step.allow_failure and not step.fallback_command:
                    errors.append(f"Required CLI tool '{cli}' for step '{step.id}' is not installed on this device.")

        return len(errors) == 0, errors

    def _run_scoped_dir(self, run_id: Optional[str] = None) -> Path:
        rid = security.validate_safe_id(run_id, "run_id") if run_id else (
            f"step-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}-{secrets.token_hex(4)}"
        )
        return security.ensure_private_dir(paths.omni_home() / "runs" / rid, mode=0o700)

    def _save_step_output(self, step_id: str, text: str, runs_dir: Path) -> Optional[str]:
        try:
            safe_sid = security.validate_safe_id(step_id, "step.id")
            step_file = security.resolve_within(runs_dir, f"{safe_sid}.stdout", reject_symlinks=True)
            security.atomic_write_text(step_file, text, mode=0o600, private_parent=True, root=runs_dir)
            return str(step_file)
        except Exception:
            return None

    def execute_step(
        self, step: Step, context: ExecutionContext, index: int = 1, total: int = 1
    ) -> StepResult:
        """Executes a single CLI step (backward-compatible standalone entry point)."""
        return self._execute_step_internal(step, context, index=index, total=total, prev_step_id=None)

    def _execute_step_internal(
        self,
        step: Step,
        context: ExecutionContext,
        *,
        index: int = 1,
        total: int = 1,
        prev_step_id: Optional[str] = None,
        run_dir: Optional[Path] = None,
        cancel_token: Optional[runtime_proc.CancelToken] = None,
        update_last: bool = True,
    ) -> StepResult:
        """Executes a single CLI step with non-blocking selector I/O and run-scoped output isolation."""
        # 1. Condition check
        if step.condition and not context.evaluate_condition(step.condition):
            if self.verbose:
                with self._print_lock:
                    print_step_header(index, total, step.id, step.cli, step.description or step.name)
                    print(f"  {BADGE_SKIP} Condition not met ({step.condition}), skipping step.")
            res = StepResult(
                step_id=step.id,
                exit_code=0,
                stdout="",
                stderr="",
                duration_sec=0.0,
                success=True,
                skipped=True,
                command_executed="",
            )
            context.register_step_result(res, update_last=update_last)
            if self.on_step_finish:
                self.on_step_finish(res)
            return res

        # 2. Resolve working directory cleanly
        if step.cwd:
            if "\x00" in str(step.cwd):
                raise security.SecurityError("null byte in step cwd")
            cwd = Path(step.cwd).expanduser().resolve()
        else:
            cwd = context.working_dir
        cwd.mkdir(parents=True, exist_ok=True)
        scoped_runs_dir = run_dir or self._run_scoped_dir()

        def _tpl_error(ex: Exception, cmd_label: str) -> StepResult:
            res = StepResult(
                step_id=step.id,
                exit_code=-1,
                stdout="",
                stderr=str(ex),
                duration_sec=0.0,
                success=False,
                skipped=False,
                error_message=str(ex),
                command_executed=cmd_label,
            )
            context.register_step_result(res, update_last=update_last)
            if self.on_step_finish:
                self.on_step_finish(res)
            return res

        # 3. Choose active command template without re-evaluating interpolated output
        try:
            cmd_preview = context.render_template(step.command, prev_step_id=prev_step_id)
        except ValueError as ex:
            return _tpl_error(ex, step.command)

        raw_tpl = step.command
        active_cmd = cmd_preview
        tried_fallback = False

        # 4. CLI check & fallback substitution
        try:
            cli_name = step.cli or (shlex.split(cmd_preview)[0] if cmd_preview else "")
            if cli_name and not self.scanner.is_available(cli_name):
                alt = self.scanner.find_alternative(cli_name)
                if alt and step.fallback_command:
                    raw_tpl = step.fallback_command
                    active_cmd = context.render_template(raw_tpl, prev_step_id=prev_step_id)
                    tried_fallback = True
                    cli_name = alt
                elif alt and (not any(c.isspace() or c in ";|&`$()" for c in alt)):
                    parts = raw_tpl.split(None, 1)
                    raw_tpl = f"{alt} {parts[1]}" if len(parts) > 1 else alt
                    active_cmd = context.render_template(raw_tpl, prev_step_id=prev_step_id)
                    cli_name = alt
                elif step.fallback_command:
                    raw_tpl = step.fallback_command
                    active_cmd = context.render_template(raw_tpl, prev_step_id=prev_step_id)
                    tried_fallback = True
        except ValueError as ex:
            return _tpl_error(ex, step.fallback_command or raw_tpl)

        if self.verbose:
            with self._print_lock:
                print_step_header(index, total, step.id, cli_name, step.description or step.name)
                print_step_command(security.sanitize_terminal_text(active_cmd))

        if self.on_step_start:
            self.on_step_start(step, index, total)

        # 5. Filtered environment & safe command preparation
        step_env = security.filtered_env(allow_fake_env=True)
        step_env["OMNICLI_RUN_DIR"] = str(scoped_runs_dir)
        try:
            if step.env:
                for k, v in step.env.items():
                    key = str(k)
                    upper = key.upper()
                    if (
                        security.is_dangerous_env_var(key)
                        or upper.startswith("OMNICLI_")
                        or upper in security._DISALLOWED_OVERRIDE_ENV_VARS
                        or "\x00" in key
                        or "=" in key
                    ):
                        continue
                    val = context.render_template(str(v), prev_step_id=prev_step_id)
                    if key.lower() in security._PROXY_ENV_NAMES:
                        val = security._strip_proxy_credentials(val)
                    elif upper == "PATH":
                        if str(v).strip() != val and ("{prev}" in str(v) or "{{" in str(v)):
                            continue
                        val = security._sanitize_path_env(val)
                        if not val:
                            continue
                    step_env[key] = val

            # 6. Execute process safely (shell=False when simple argv; env-bound vars when /bin/sh needed)
            run_argv = context.render_argv(raw_tpl, prev_step_id=prev_step_id)
            exec_env = dict(step_env)
            if run_argv is not None:
                popen_target = run_argv
            else:
                sh_cmd, tpl_env = context.render_shell_with_env(raw_tpl, prev_step_id=prev_step_id)
                exec_env.update(tpl_env)
                popen_target = ["/bin/sh", "-c", sh_cmd]
        except ValueError as ex:
            return _tpl_error(ex, active_cmd)

        def _on_out_line(line: str) -> None:
            if self.verbose:
                with self._print_lock:
                    print_step_output_line(cli_name, security.sanitize_terminal_text(line))

        def _on_err_line(line: str) -> None:
            if self.verbose and line:
                with self._print_lock:
                    print_step_output_line(cli_name, f"{c_red(security.sanitize_terminal_text(line))}")

        proc_res = runtime_proc.run_monitored(
            popen_target,
            cwd=cwd,
            env=exec_env,
            timeout=step.timeout_sec,
            cancel_token=cancel_token,
            on_stdout_line=_on_out_line,
            on_stderr_line=_on_err_line,
            capture_stderr=True,
        )

        if proc_res.timed_out:
            if self.verbose:
                with self._print_lock:
                    print(f"  {BADGE_FAILED} Timed out after {step.timeout_sec} seconds")
            result = StepResult(
                step_id=step.id,
                exit_code=124,
                stdout=proc_res.stdout,
                stderr=proc_res.stderr or "Timeout expired",
                duration_sec=proc_res.duration_sec,
                success=False,
                skipped=False,
                error_message=f"Timeout after {step.timeout_sec}s",
                command_executed=active_cmd,
            )
        elif proc_res.cancelled:
            result = StepResult(
                step_id=step.id,
                exit_code=130,
                stdout=proc_res.stdout,
                stderr=proc_res.stderr or "Cancelled",
                duration_sec=proc_res.duration_sec,
                success=False,
                skipped=False,
                error_message="Pipeline cancelled",
                command_executed=active_cmd,
            )
        elif proc_res.error:
            if self.verbose:
                with self._print_lock:
                    print(f"  {BADGE_FAILED} Execution error: {proc_res.error}")
            result = StepResult(
                step_id=step.id,
                exit_code=proc_res.exit_code,
                stdout=proc_res.stdout,
                stderr=proc_res.stderr or proc_res.error,
                duration_sec=proc_res.duration_sec,
                success=False,
                skipped=False,
                error_message=proc_res.error,
                command_executed=active_cmd,
            )
        else:
            success = proc_res.exit_code == 0
            if not success and not tried_fallback and step.fallback_command:
                if self.verbose:
                    with self._print_lock:
                        print(f"  {BADGE_WARN} Step failed with exit code {proc_res.exit_code}. Attempting fallback...")
                return self._run_command_fallback(
                    step,
                    step.fallback_command,
                    cwd,
                    step_env,
                    cli_name,
                    context,
                    proc_res.duration_sec,
                    prev_step_id=prev_step_id,
                    run_dir=scoped_runs_dir,
                    cancel_token=cancel_token,
                    update_last=update_last,
                )

            badge = BADGE_SUCCESS if success else BADGE_FAILED
            status_msg = (
                f"completed in {proc_res.duration_sec:.2f}s"
                if success
                else f"failed with exit code {proc_res.exit_code} ({proc_res.duration_sec:.2f}s)"
            )
            if self.verbose:
                with self._print_lock:
                    print(f"  {badge} {status_msg}")

            out_file_path = self._save_step_output(step.id, proc_res.stdout, scoped_runs_dir)
            result = StepResult(
                step_id=step.id,
                exit_code=proc_res.exit_code,
                stdout=proc_res.stdout,
                stderr=proc_res.stderr,
                duration_sec=proc_res.duration_sec,
                success=success,
                skipped=False,
                error_message=None if success else f"Command exited with code {proc_res.exit_code}",
                command_executed=active_cmd,
                output_file=out_file_path,
            )

        context.register_step_result(result, update_last=update_last)
        if self.on_step_finish:
            self.on_step_finish(result)
        return result

    def _run_command_fallback(
        self,
        step: Step,
        raw_cmd_tpl: str,
        cwd: Path,
        env: Dict[str, str],
        cli_name: str,
        context: ExecutionContext,
        prior_elapsed: float,
        *,
        prev_step_id: Optional[str] = None,
        run_dir: Optional[Path] = None,
        cancel_token: Optional[runtime_proc.CancelToken] = None,
        update_last: bool = True,
    ) -> StepResult:
        """Executes a fallback command cleanly without shell injection."""
        try:
            cmd_preview = context.render_template(raw_cmd_tpl, prev_step_id=prev_step_id)
            if self.verbose:
                with self._print_lock:
                    print_step_command(security.sanitize_terminal_text(cmd_preview))

            run_argv = context.render_argv(raw_cmd_tpl, prev_step_id=prev_step_id)
            exec_env = dict(env)
            if run_argv is not None:
                run_target = run_argv
            else:
                sh_cmd, tpl_env = context.render_shell_with_env(raw_cmd_tpl, prev_step_id=prev_step_id)
                exec_env.update(tpl_env)
                run_target = ["/bin/sh", "-c", sh_cmd]
        except ValueError as ex:
            result = StepResult(
                step_id=step.id,
                exit_code=-1,
                stdout="",
                stderr=str(ex),
                duration_sec=prior_elapsed,
                success=False,
                skipped=False,
                error_message=str(ex),
                command_executed=raw_cmd_tpl,
            )
            context.register_step_result(result, update_last=update_last)
            if self.on_step_finish:
                self.on_step_finish(result)
            return result

        proc_res = runtime_proc.run_monitored(
            run_target,
            cwd=cwd,
            env=exec_env,
            timeout=step.timeout_sec,
            cancel_token=cancel_token,
            capture_stderr=True,
        )
        duration = prior_elapsed + proc_res.duration_sec
        if proc_res.error or proc_res.timed_out or proc_res.cancelled:
            result = StepResult(
                step_id=step.id,
                exit_code=124 if proc_res.timed_out else proc_res.exit_code,
                stdout=proc_res.stdout,
                stderr=proc_res.stderr or proc_res.error or "Fallback failed",
                duration_sec=duration,
                success=False,
                skipped=False,
                error_message=proc_res.error or ("Fallback timed out" if proc_res.timed_out else "Fallback cancelled"),
                command_executed=cmd_preview,
            )
        else:
            success = proc_res.exit_code == 0
            if self.verbose:
                badge = BADGE_SUCCESS if success else BADGE_FAILED
                with self._print_lock:
                    print(f"  {badge} Fallback completed in {duration:.2f}s (code {proc_res.exit_code})")
            scoped_runs_dir = run_dir or self._run_scoped_dir()
            out_file_path = self._save_step_output(step.id, proc_res.stdout, scoped_runs_dir)
            result = StepResult(
                step_id=step.id,
                exit_code=proc_res.exit_code,
                stdout=proc_res.stdout,
                stderr=proc_res.stderr,
                duration_sec=duration,
                success=success,
                skipped=False,
                error_message=None if success else f"Fallback exited with code {proc_res.exit_code}",
                command_executed=cmd_preview,
                output_file=out_file_path,
            )

        context.register_step_result(result, update_last=update_last)
        if self.on_step_finish:
            self.on_step_finish(result)
        return result

    def _build_execution_layers(self, steps: List[Step]) -> List[List[Step]]:
        """Validate DAG strictly with Kahn's algorithm and group into concurrent topological layers."""
        return dag.validate_and_build(steps).layers

    def run(
        self,
        pipeline: Pipeline,
        working_dir: Optional[str] = None,
        parallel: Optional[bool] = None,
    ) -> PipelineResult:
        """Runs an entire pipeline with strict DAG validation and deterministic execution."""
        target_dir = working_dir or pipeline.working_dir or os.getcwd()
        context = ExecutionContext(working_dir=target_dir, variables=pipeline.variables)

        # Pre-flight check (validates DAG structure AND CLI tools)
        valid, errors = self.validate_pipeline(pipeline)
        if not valid:
            with self._print_lock:
                print(f"\n{BADGE_FAILED} Pipeline Pre-flight Validation Failed:")
                for err in errors:
                    print(f"  • {c_red(err)}")
            return PipelineResult(
                pipeline_name=pipeline.name,
                success=False,
                total_duration_sec=0.0,
                failed_count=len(errors),
            )

        plan = dag.validate_and_build(pipeline.steps)
        run_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}-{secrets.token_hex(4)}"
        run_dir = self._run_scoped_dir(run_id)
        start_time = time.monotonic()
        is_parallel = parallel if parallel is not None else pipeline.parallel

        if is_parallel and self.verbose:
            with self._print_lock:
                print(f"  {c_cyan('⚡ Concurrent Mode Activated')} ({len(plan.layers)} DAG layers)")

        with runtime_proc.CancelToken() as cancel_token:
            def _exec_step(step: Step, index: int, total: int, prev_step_id: Optional[str]) -> StepResult:
                return self._execute_step_internal(
                    step,
                    context,
                    index=index,
                    total=total,
                    prev_step_id=prev_step_id,
                    run_dir=run_dir,
                    cancel_token=cancel_token,
                    update_last=not is_parallel,
                )

            def _on_skip(res: StepResult) -> None:
                context.register_step_result(res, update_last=False)
                if self.on_step_finish:
                    self.on_step_finish(res)

            step_results, overall_success = dag.run_dag(
                plan,
                _exec_step,
                parallel=is_parallel,
                on_failure=pipeline.on_failure,
                cancel_token=cancel_token,
                on_skip=_on_skip,
            )

        executed = sum(1 for r in step_results.values() if not r.skipped and r.success)
        failed = sum(1 for r in step_results.values() if not r.skipped and not r.success)
        skipped = sum(1 for r in step_results.values() if r.skipped)
        total_duration = time.monotonic() - start_time

        if self.verbose:
            self._print_pipeline_summary(pipeline.name, overall_success, total_duration, step_results)

        return PipelineResult(
            pipeline_name=pipeline.name,
            success=overall_success,
            total_duration_sec=total_duration,
            step_results=step_results,
            executed_count=executed,
            failed_count=failed,
            skipped_count=skipped,
        )

    def _print_pipeline_summary(
        self, name: str, success: bool, duration: float, results: Dict[str, StepResult]
    ):
        with self._print_lock:
            status_text = c_green("COMPLETED SUCCESSFULLY") if success else c_red("FAILED")
            print(f"\n{c_bold('Pipeline Summary:')} {c_cyan(name)} ─ {status_text} in {duration:.2f}s\n")

            headers = ["Step ID", "Status", "Exit Code", "Duration", "Executed Command"]
            rows = []
            for sid, res in results.items():
                if res.skipped:
                    st = c_dim("SKIPPED")
                elif res.success:
                    st = c_green("PASSED")
                else:
                    st = c_red("FAILED")

                cmd_short = res.command_executed
                if len(cmd_short) > 40:
                    cmd_short = cmd_short[:37] + "..."

                rows.append([
                    sid,
                    st,
                    str(res.exit_code),
                    f"{res.duration_sec:.2f}s",
                    cmd_short or "-",
                ])

            print_table(headers, rows)
