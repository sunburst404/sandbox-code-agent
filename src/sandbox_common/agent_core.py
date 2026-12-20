"""Dependency-free model and tool loop shared by both execution modes."""
import time
from contextlib import contextmanager

from .errors import (FormatError, InterruptAgentFlow, LimitsExceeded, SandboxExecutionError,
                     SandboxTransportError, Submitted, TimeExceeded)


class AgentLoop:
    def run_steps(self):
        while True:
            try:
                self.step()
                self.n_consecutive_format_errors = 0  # reset on any clean step
            except FormatError as e:
                # The call was billed before parsing failed, so query() never got to charge it.
                self.cost += e.messages[0].get("extra", {}).get("cost", 0.0)
                self.n_consecutive_format_errors += 1
                if 0 < self.config.max_consecutive_format_errors <= self.n_consecutive_format_errors:
                    limit = self._report_limit("format_error_limit", self.n_consecutive_format_errors,
                                               self.config.max_consecutive_format_errors)
                    self.add_messages(
                        *e.messages,
                        {
                            "role": "exit",
                            "content": "RepeatedFormatError",
                            "extra": {"exit_status": "RepeatedFormatError", "submission": "", **limit},
                        },
                    )
                else:
                    self.add_messages(*e.messages)
            except InterruptAgentFlow as e:
                self.add_messages(*e.messages)
            except Exception as e:
                self.handle_uncaught_exception(e)
                raise
            finally:
                if self.config.output_path:
                    self.save(self.config.output_path)
            if self.messages[-1].get("role") == "exit":
                break
        return self.messages[-1].get("extra", {})

    def step(self) -> list[dict]:
        """Query the LM, execute actions."""
        return self.execute_actions(self.query())

    def query(self) -> dict:
        """Query the model and return model messages. Override to add hooks."""
        limits = (
            ("step_limit", self.n_calls, self.config.step_limit, LimitsExceeded),
            ("cost_limit", self.cost, self.config.cost_limit, LimitsExceeded),
            ("wall_time_limit", int(time.time() - self._start_time), self.config.wall_time_limit_seconds, TimeExceeded),
        )
        for reason, value, limit, exception in limits:
            if 0 < limit <= value:
                status = exception.__name__
                details = self._report_limit(reason, value, limit)
                raise exception({"role": "exit", "content": status,
                                 "extra": {"exit_status": status, "submission": "", **details}})
        self.n_calls += 1
        with self._measure("模型轮次"):
            message = self.model.query(self.messages)
        self.cost += message.get("extra", {}).get("cost", 0.0)
        self.add_messages(message)
        return message

    def _report_limit(self, reason: str, value: int | float, limit: int | float) -> dict:
        details = {"reason": reason, "value": round(value, 4), "limit": limit}
        if self.on_progress:
            self.on_progress("运行达到上限", {"round": self.n_calls, **details})
        return details

    @contextmanager
    def _measure(self, phase: str, **details):
        details["round"] = self.n_calls
        result = {"status": "succeeded"}
        if self.on_progress:
            self.on_progress(f"{phase}开始", details)
        start = time.monotonic()
        try:
            yield result
        except Submitted:
            result.update(status="submitted", exit_code=0)
            raise
        except SandboxExecutionError as error:
            result.update(status=error.state, execution_id=error.execution_id, error_type=type(error).__name__)
            raise
        except (Exception, KeyboardInterrupt) as error:
            if isinstance(error, SandboxTransportError):
                status = "unknown"
            elif isinstance(error, FormatError):
                status = "format_error"
            else:
                status = "interrupted" if isinstance(error, KeyboardInterrupt) else "error"
            result.update(status=status, error_type=type(error).__name__)
            raise
        finally:
            if self.on_progress:
                self.on_progress(f"{phase}结果", {**details, **result,
                                                  "duration_ms": round((time.monotonic() - start) * 1000)})

    def execute_actions(self, message: dict) -> list[dict]:
        """Execute actions in message, add observation messages, return them."""
        outputs = []
        try:
            for action in message.get("extra", {}).get("actions", []):
                with self._measure("工具执行", tool=action.get("name", "bash"),
                                   tool_call_id=action.get("tool_call_id")) as diagnostic:
                    if action.get("error"):
                        outputs.append({"output": "", "returncode": 1, "exception_info": action["error"]})
                        diagnostic.update(status="rejected", exit_code=1)
                    else:
                        if self.on_action:
                            self.on_action(action, None)
                        try:
                            output = self._execute_action(action)
                        except SandboxExecutionError as error:
                            if self.on_action:
                                self.on_action(action, {"exception_info": str(error), "extra": {
                                    "sandbox_state": error.state, "execution_id": error.execution_id,
                                    "workspace_state": error.workspace_state,
                                }})
                            raise
                        outputs.append(output)
                        extra = output.get("extra", {})
                        exit_code = output.get("returncode")
                        status = extra.get("sandbox_state")
                        if status is None:
                            status = "error" if output.get("exception_info") else ("succeeded" if exit_code == 0 else "failed")
                        diagnostic.update(status=status, exit_code=exit_code)
                        if extra.get("execution_id"):
                            diagnostic["execution_id"] = extra["execution_id"]
                        if self.on_action:
                            self.on_action(action, output)
        except Submitted:
            outputs.append({"output": "Task submitted.", "returncode": 0, "exception_info": ""})
            if self.on_action:
                self.on_action(action, outputs[-1])
            self.add_messages(*self.model.format_observation_messages(message, outputs, self.get_template_vars()))
            raise
        return self.add_messages(*self.model.format_observation_messages(message, outputs, self.get_template_vars()))

    def _execute_action(self, action: dict) -> dict:
        if action.get("name") != "submit":
            return self.env.execute(action)
        arguments = action.get("arguments", {})
        answer = arguments.get("answer") if isinstance(arguments, dict) else None
        if not isinstance(answer, str) or not answer.strip() or set(arguments) != {"answer"}:
            return {"output": "", "returncode": 1, "exception_info": "submit requires a non-empty answer string.",
                    "extra": {"sandbox_state": "rejected"}}
        raise Submitted({"role": "exit", "content": answer,
                         "extra": {"exit_status": "Submitted", "submission": answer}})
