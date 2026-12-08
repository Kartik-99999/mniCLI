"""
Pipeline Execution and Orchestration Engine for OmniCLI.
Runs multi-CLI steps in order, passing context, streaming outputs,
and managing fallbacks and error handling.
"""

import concurrent.futures
import os
import shlex
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

from omnicli import paths, security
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
        """Pre-flight check: verifies that required CLIs are available or have alternatives."""
        errors = []
        for step in pipeline.steps:
            cli = step.cli.strip().split()[0] if step.cli else ""
            if not cli:
                # Derive from command
                parts = shlex.split(step.command) if step.command else []
                cli = parts[0] if parts else ""

            if not cli:
                errors.append(f"Step '{step.id}' has no CLI binary or command specified.")
                continue

            # Skip pre-flight check if CLI is a local relative or generated path (e.g., .venv/bin/pip or ./bin/app)
            if cli.startswith(".") or "/" in cli:
                continue

            if not self.scanner.is_available(cli):
                alt = self.scanner.find_alternative(cli)
                if alt:
                    if self.verbose:
                        print(f"  {BADGE_WARN} CLI '{cli}' not found, will attempt alternative '{alt}' for step '{step.id}'")
                elif not step.allow_failure and not step.fallback_command:
                    errors.append(f"Required CLI tool '{cli}' for step '{step.id}' is not installed on this device.")

        return len(errors) == 0, errors

    def execute_step(
        self, step: Step, context: ExecutionContext, index: int = 1, total: int = 1
    ) -> StepResult:
        """Executes a single CLI step."""
        # 1. Condition check
        if step.condition and not context.evaluate_condition(step.condition):
            if self.verbose:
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
            context.register_step_result(res)
            return res

        # 2. Resolve working directory cleanly
        if step.cwd:
            if "\x00" in str(step.cwd):
                raise security.SecurityError("null byte in step cwd")
            cwd = Path(step.cwd).expanduser().resolve()
        else:
            cwd = context.working_dir
        cwd.mkdir(parents=True, exist_ok=True)

        # 3. Choose active command template without re-evaluating interpolated output
        cmd_preview = context.render_template(step.command)
        raw_tpl = step.command
        active_cmd = cmd_preview
        used_fallback = False

        # 4. CLI check & fallback substitution
        cli_name = step.cli or (shlex.split(cmd_preview)[0] if cmd_preview else "")

        if cli_name and not self.scanner.is_available(cli_name):
            alt = self.scanner.find_alternative(cli_name)
            if alt and step.fallback_command:
                raw_tpl = step.fallback_command
                active_cmd = context.render_template(raw_tpl)
                used_fallback = True
                cli_name = alt
            elif alt:
                parts = raw_tpl.split(None, 1)
                raw_tpl = f"{alt} {parts[1]}" if len(parts) > 1 else alt
                active_cmd = context.render_template(raw_tpl)
                cli_name = alt
            elif step.fallback_command:
                raw_tpl = step.fallback_command
                active_cmd = context.render_template(raw_tpl)
                used_fallback = True

        if self.verbose:
            with self._print_lock:
                print_step_header(index, total, step.id, cli_name, step.description or step.name)
                print_step_command(security.sanitize_terminal_text(active_cmd))

        if self.on_step_start:
            self.on_step_start(step, index, total)

        # 5. Filtered environment
        step_env = security.filtered_env(allow_fake_env=True)
        if step.env:
            for k, v in step.env.items():
                key = str(k)
                if security.is_dangerous_env_var(key) or key.upper().startswith("OMNICLI_") or "\x00" in key or "=" in key:
                    continue
                val = context.render_template(str(v))
                if key.lower() in security._PROXY_ENV_NAMES:
                    val = security._strip_proxy_credentials(val)
                elif key.upper() == "PATH":
                    val = security._sanitize_path_env(val)
                    if not val:
                        continue
                step_env[key] = val

        # 6. Execute process safely (shell=False when simple argv; env-bound vars when /bin/sh needed)
        start_time = time.time()
        stdout_lines: List[str] = []
        stderr_lines: List[str] = []

        run_argv = context.render_argv(raw_tpl)
        exec_env = dict(step_env)
        if run_argv is not None:
            popen_target = run_argv
            use_shell = False
        else:
            sh_cmd, tpl_env = context.render_shell_with_env(raw_tpl)
            exec_env.update(tpl_env)
            popen_target = ["/bin/sh", "-c", sh_cmd]
            use_shell = False

        try:
            process = subprocess.Popen(
                popen_target,
                shell=use_shell,
                cwd=str(cwd),
                env=exec_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )

            # Stream output live
            if process.stdout:
                for line in iter(process.stdout.readline, ""):
                    stdout_lines.append(line)
                    if self.verbose:
                        with self._print_lock:
                            print_step_output_line(cli_name, security.sanitize_terminal_text(line))

            # Wait for completion
            _, err_out = process.communicate(timeout=step.timeout_sec)
            if err_out:
                stderr_lines.append(err_out)
                if self.verbose:
                    with self._print_lock:
                        for err_line in err_out.strip().split("\n"):
                            if err_line:
                                print_step_output_line(
                                    cli_name, f"{c_red(security.sanitize_terminal_text(err_line))}"
                                )

            duration = time.time() - start_time
            exit_code = process.returncode
            success = (exit_code == 0)

            # Check if fallback needed on failure
            if not success and not used_fallback and step.fallback_command:
                if self.verbose:
                    with self._print_lock:
                        print(f"  {BADGE_WARN} Step failed with exit code {exit_code}. Attempting fallback...")
                return self._run_command_fallback(step, step.fallback_command, cwd, step_env, cli_name, context, start_time)

            badge = BADGE_SUCCESS if success else BADGE_FAILED
            status_msg = f"completed in {duration:.2f}s" if success else f"failed with exit code {exit_code} ({duration:.2f}s)"
            if self.verbose:
                with self._print_lock:
                    print(f"  {badge} {status_msg}")

            # Save step output to file for inter-CLI file references
            out_file_path = None
            try:
                safe_sid = security.validate_safe_id(step.id, "step.id")
                runs_dir = security.ensure_private_dir(paths.omni_home() / "runs", mode=0o700)
                step_file = security.resolve_within(runs_dir, f"{safe_sid}.stdout", reject_symlinks=True)
                security.atomic_write_text(step_file, "".join(stdout_lines), mode=0o600, private_parent=True)
                out_file_path = str(step_file)
            except Exception:
                pass

            result = StepResult(
                step_id=step.id,
                exit_code=exit_code,
                stdout="".join(stdout_lines),
                stderr="".join(stderr_lines),
                duration_sec=duration,
                success=success,
                skipped=False,
                error_message=None if success else f"Command exited with code {exit_code}",
                command_executed=active_cmd,
                output_file=out_file_path,
            )

        except subprocess.TimeoutExpired:
            process.kill()
            duration = time.time() - start_time
            if self.verbose:
                print(f"  {BADGE_FAILED} Timed out after {step.timeout_sec} seconds")
            result = StepResult(
                step_id=step.id,
                exit_code=-1,
                stdout="".join(stdout_lines),
                stderr="Timeout expired",
                duration_sec=duration,
                success=False,
                skipped=False,
                error_message=f"Timeout after {step.timeout_sec}s",
                command_executed=active_cmd,
            )

        except Exception as ex:
            duration = time.time() - start_time
            if self.verbose:
                print(f"  {BADGE_FAILED} Execution error: {ex}")
            result = StepResult(
                step_id=step.id,
                exit_code=-1,
                stdout="".join(stdout_lines),
                stderr=str(ex),
                duration_sec=duration,
                success=False,
                skipped=False,
                error_message=str(ex),
                command_executed=active_cmd,
            )

        context.register_step_result(result)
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
        start_time: float,
    ) -> StepResult:
        """Executes a fallback command cleanly without shell injection."""
        cmd_preview = context.render_template(raw_cmd_tpl)
        if self.verbose:
            with self._print_lock:
                print_step_command(security.sanitize_terminal_text(cmd_preview))

        run_argv = context.render_argv(raw_cmd_tpl)
        exec_env = dict(env)
        if run_argv is not None:
            run_target = run_argv
        else:
            sh_cmd, tpl_env = context.render_shell_with_env(raw_cmd_tpl)
            exec_env.update(tpl_env)
            run_target = ["/bin/sh", "-c", sh_cmd]

        try:
            res = subprocess.run(
                run_target,
                shell=False,
                cwd=str(cwd),
                env=exec_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=step.timeout_sec,
            )
            duration = time.time() - start_time
            success = (res.returncode == 0)
            if self.verbose:
                badge = BADGE_SUCCESS if success else BADGE_FAILED
                with self._print_lock:
                    print(f"  {badge} Fallback completed in {duration:.2f}s (code {res.returncode})")

            result = StepResult(
                step_id=step.id,
                exit_code=res.returncode,
                stdout=res.stdout,
                stderr=res.stderr,
                duration_sec=duration,
                success=success,
                skipped=False,
                command_executed=cmd_preview,
            )
        except Exception as ex:
            duration = time.time() - start_time
            result = StepResult(
                step_id=step.id,
                exit_code=-1,
                stdout="",
                stderr=str(ex),
                duration_sec=duration,
                success=False,
                skipped=False,
                error_message=f"Fallback failed: {ex}",
                command_executed=cmd_preview,
            )

        context.register_step_result(result)
        if self.on_step_finish:
            self.on_step_finish(result)
        return result

    def _build_execution_layers(self, steps: List[Step]) -> List[List[Step]]:
        """Groups steps into concurrent topological execution layers based on dependencies."""
        step_map = {s.id: s for s in steps}
        completed: Set[str] = set()
        remaining = list(steps)
        layers: List[List[Step]] = []

        while remaining:
            current_layer: List[Step] = []
            for step in remaining:
                if all(dep in completed for dep in step.depends_on):
                    current_layer.append(step)

            if not current_layer:
                # If there are unresolved or circular dependencies, fallback remaining sequentially
                for step in remaining:
                    layers.append([step])
                break

            layers.append(current_layer)
            for s in current_layer:
                completed.add(s.id)
                remaining.remove(s)

        return layers

    def run(
        self,
        pipeline: Pipeline,
        working_dir: Optional[str] = None,
        parallel: Optional[bool] = None,
    ) -> PipelineResult:
        """Runs an entire pipeline from start to finish with sequential or parallel execution."""
        target_dir = working_dir or pipeline.working_dir or os.getcwd()
        context = ExecutionContext(working_dir=target_dir, variables=pipeline.variables)

        # Pre-flight check
        valid, errors = self.validate_pipeline(pipeline)
        if not valid:
            print(f"\n{BADGE_FAILED} Pipeline Pre-flight Validation Failed:")
            for err in errors:
                print(f"  • {c_red(err)}")
            return PipelineResult(
                pipeline_name=pipeline.name,
                success=False,
                total_duration_sec=0.0,
                failed_count=len(errors),
            )

        start_time = time.time()
        step_results: Dict[str, StepResult] = {}
        executed = 0
        failed = 0
        skipped = 0

        total_steps = len(pipeline.steps)
        overall_success = True
        is_parallel = parallel if parallel is not None else pipeline.parallel

        if is_parallel:
            layers = self._build_execution_layers(pipeline.steps)
            if self.verbose:
                print(f"  {c_cyan('⚡ Concurrent Mode Activated')} ({len(layers)} execution layers)")

            step_counter = 0
            for layer_idx, layer in enumerate(layers, start=1):
                if len(layer) == 1:
                    step = layer[0]
                    step_counter += 1
                    res = self.execute_step(step, context, index=step_counter, total=total_steps)
                    step_results[step.id] = res
                    if res.skipped:
                        skipped += 1
                    elif res.success:
                        executed += 1
                    else:
                        failed += 1
                        if not step.allow_failure:
                            overall_success = False
                            if pipeline.on_failure == "abort":
                                break
                else:
                    # Execute multiple steps concurrently in thread pool
                    if self.verbose:
                        layer_names = ", ".join(f"<{s.cli}>" for s in layer)
                        print(f"\n{c_bold(c_magenta('--- Concurrent Layer:'))} {layer_names} {c_magenta('---')}")

                    with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(layer), 8)) as executor:
                        future_to_step = {}
                        for idx, step in enumerate(layer, start=step_counter + 1):
                            f = executor.submit(self.execute_step, step, context, idx, total_steps)
                            future_to_step[f] = step
                        step_counter += len(layer)

                        for future in concurrent.futures.as_completed(future_to_step):
                            res = future.result()
                            step_results[res.step_id] = res
                            if res.skipped:
                                skipped += 1
                            elif res.success:
                                executed += 1
                            else:
                                failed += 1
                                if not future_to_step[future].allow_failure:
                                    overall_success = False

                if not overall_success and pipeline.on_failure == "abort":
                    if self.verbose:
                        print(f"\n{BADGE_FAILED} Aborting pipeline due to failure in layer {layer_idx}.")
                    break
        else:
            for idx, step in enumerate(pipeline.steps, start=1):
                res = self.execute_step(step, context, index=idx, total=total_steps)
                step_results[step.id] = res

                if res.skipped:
                    skipped += 1
                elif res.success:
                    executed += 1
                else:
                    failed += 1
                    if not step.allow_failure:
                        overall_success = False
                        if pipeline.on_failure == "abort":
                            if self.verbose:
                                print(f"\n{BADGE_FAILED} Aborting pipeline due to step '{step.id}' failure.")
                            break

        total_duration = time.time() - start_time

        # Print summary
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
