"""One isolated desktop run using the unchanged runtime loop and JSON-line input."""

import json
import sys
from contextlib import nullcontext
from pathlib import Path
from uuid import uuid4

from vera.agents.hindsight import HindsightInteractiveAgent
from vera.agents.stateful import StatefulInteractiveAgent
from vera.desktop.protocol import delegated_output, send
from vera.exceptions import LimitsExceeded, Submitted, UserInterruption
from vera.models.utils.content_string import get_content_string


class DesktopAgent(StatefulInteractiveAgent):
    """Adapt message observation and input outside the inherited Agent Loop.

    A fresh process receives the previous conversation, which is inserted when
    the base loop initializes the next task. All tool dispatch still goes through
    the runtime registry and RunStore receipts. Confirmation waits for a scoped
    desktop reply on stdin; absent input denies execution.
    """

    def __init__(self, *args, **kwargs):
        workspace = kwargs.pop("desktop_workspace", None)
        self.tool_call_limit = kwargs.pop("desktop_tool_call_limit", 500)
        self.tool_calls = 0
        super().__init__(*args, **kwargs)
        if workspace and callable(getattr(self.model, "bind_tool_registry", None)):
            from vera.desktop.project_tools import register_project_tools
            from vera.tools import make_tool_registry

            if self.tool_registry is None:
                self.tool_registry = make_tool_registry(self.env)
                self.model.bind_tool_registry(self.tool_registry)
            register_project_tools(self.tool_registry, Path(workspace))
        self.prior_messages = []
        self.human_dispatched = False
        self.action_message = None
        self.action_outputs = []

    def query(self):
        """Checkpoint input before querying; human mode runs exactly the submitted command."""
        send("runtime_history", messages=self.messages)
        if self.config.mode != "human":
            if self.n_consecutive_format_errors:
                send("retry", reason="format")
            return super().query()
        if self.human_dispatched:
            raise Submitted(
                {
                    "role": "exit",
                    "content": "Human command completed.",
                    "extra": {"exit_status": "Submitted", "submission": "Human command completed."},
                }
            )
        self.human_dispatched = True
        message = {
            "role": "assistant",
            "content": "Run the user-entered command.",
            "extra": {"actions": [{"command": self.extra_template_vars["task"], "tool_call_id": uuid4().hex}]},
        }
        self.add_messages(message)
        return message

    def execute_actions(self, message: dict) -> list[dict]:
        """Retain completed tool outputs while the inherited loop owns dispatch and approval."""
        self.action_message, self.action_outputs = message, []
        try:
            return super().execute_actions(message)
        finally:
            self.action_message, self.action_outputs = None, []

    def _checkpoint_actions(self) -> None:
        """Build adapter-valid interrupted history, including one result per tool call.

        Pending calls are explicitly uncertain, never executed from partial model
        arguments. Actual model history remains untouched during the current run.
        """
        if self.action_message is None:
            return
        pending = len(self.action_message.get("extra", {}).get("actions", [])) - len(self.action_outputs)
        outputs = self.action_outputs + [
            {
                "output": "",
                "returncode": -1,
                "exception_info": "Interrupted or not executed; inspect state before retrying.",
            }
            for _ in range(pending)
        ]
        observations = self.model.format_observation_messages(self.action_message, outputs, self.get_template_vars())
        send("runtime_history", messages=self.messages + observations)

    def add_messages(self, *messages: dict) -> list[dict]:
        if not self.messages and self.prior_messages:
            if self.config.instance_template == "{{task}}" and getattr(self.model.config, "allow_text_final", False):
                from vera.desktop.prompts import refresh_legacy_history

                self.prior_messages = refresh_legacy_history(self.prior_messages, self.get_template_vars())
            # Refresh the system instructions on each task so edited global rules
            # apply to existing conversations without deleting their history.
            self.messages.extend(message for message in messages if message.get("role") == "system")
            self.messages.extend(message for message in self.prior_messages if message.get("role") != "system")
            self.prior_messages = []
            messages = tuple(message for message in messages if message.get("role") != "system")
        for message in messages:
            for action in message.get("extra", {}).get("actions", []):
                action.setdefault("tool_call_id", uuid4().hex)
            if message.get("role") == "assistant" or message.get("object") == "response":
                send("message", message=message, runtimeIndex=len(self.messages))
            elif message.get("role") == "exit":
                content = get_content_string(message)
                if (
                    content
                    and message.get("extra", {}).get("exit_status") == "Submitted"
                    and not message.get("extra", {}).get("text_final")
                ):
                    send("message", message={"role": "assistant", "content": content, "extra": {}})
                elif message.get("extra", {}).get("exit_status") not in {None, "", "Submitted"}:
                    send("notice", text="Run stopped: " + str(message["extra"]["exit_status"]))
        return super().add_messages(*messages)

    def _ask_confirmation_or_interrupt(self, commands, *, tool_calls=()):
        if self.config.mode != "confirm":
            return
        actions = [{"tool": "bash", "arguments": {"command": command}} for command in commands]
        actions += list(tool_calls)
        for action in actions:
            if action.get("tool") == "bash" and not self._should_ask_confirmation(
                action.get("arguments", {}).get("command", "")
            ):
                continue
            request_id = uuid4().hex
            send("approval", requestId=request_id, action=action)
            reply = sys.stdin.readline()
            value = json.loads(reply) if reply else {}
            if value.get("requestId") != request_id or value.get("answer") not in {"allow", "allowAlways", "allowDir"}:
                raise UserInterruption({"role": "user", "content": "User denied this operation."})

    def _prompt_and_handle_slash_commands(self, *_args, **_kwargs):
        request_id = uuid4().hex
        send("human_input", requestId=request_id)
        value = json.loads(sys.stdin.readline() or "{}")
        if value.get("requestId") != request_id or not isinstance(value.get("text"), str):
            raise EOFError("Human command input cancelled.")
        return value["text"]

    def _execute_action(self, action: dict) -> dict:
        if self.tool_calls >= self.tool_call_limit:
            raise LimitsExceeded(
                {"role": "exit", "content": "Tool call limit reached.", "extra": {"exit_status": "LimitsExceeded"}}
            )
        self.tool_calls += 1
        call_id = action.setdefault("tool_call_id", uuid4().hex)
        name = action.get("tool", "bash")
        arguments = action.get("arguments", {"command": action.get("command", "")})
        self._checkpoint_actions()
        send("tool_start", toolCallId=call_id, toolName=name, args=arguments)
        try:
            with delegated_output(call_id) if name == "subagent_run" else nullcontext():
                result = super()._execute_action(action)
        except BaseException:
            send("tool_end", toolCallId=call_id, toolName=name, result={"output": "Operation interrupted or finished."})
            raise
        self.action_outputs.append(result)
        self._checkpoint_actions()
        send("tool_end", toolCallId=call_id, toolName=name, result=result)
        return result


class DesktopHindsightAgent(DesktopAgent, HindsightInteractiveAgent):
    """Keep Hindsight recall/context projection while adapting desktop input and events."""


def main() -> None:
    """Read a private stdin request; never put decrypted credentials in argv or a request file."""
    import contextlib

    from vera.runtime import open_agent_runtime
    from vera.storage import RunStore

    request = json.loads(sys.stdin.readline())
    config = request["config"]
    provider_ref = config.pop("desktop_provider_ref", None)
    state_dir = config.pop("desktop_state_dir", None)
    if provider_ref and state_dir:
        from vera.desktop.providers import restore_model_config

        restore_model_config(config, state_dir, provider_ref)
    model = config.get("model", {})
    if model.get("model_class", "litellm") in {"litellm", "litellm_response"}:
        model["model_class"] = (
            "vera.desktop.streaming.StreamingResponsesModel"
            if model.get("model_class") == "litellm_response"
            else "vera.desktop.streaming.StreamingChatModel"
        )
    for role in config.get("subagents", {}).get("roles", {}).values():
        child = role.get("model")
        if child and child.get("model_class", "litellm") in {"litellm", "litellm_response"}:
            child["model_class"] = (
                "vera.desktop.streaming.StreamingResponsesModel"
                if child.get("model_class") == "litellm_response"
                else "vera.desktop.streaming.StreamingChatModel"
            )
    memory_agent = config.get("agent", {}).get("agent_class") in {"hindsight", "hindsight_interactive"} or any(
        key in config.get("agent", {}) for key in ("memory_bank_id", "memory_mode", "context_budget_chars")
    )
    config.setdefault("agent", {}).update(
        agent_class="vera.desktop.worker.DesktopHindsightAgent" if memory_agent else "vera.desktop.worker.DesktopAgent",
        confirm_exit=False,
        output_path=request["trajectory"],
    )

    def run_turn(task, history, remaining=None):
        from copy import deepcopy

        selected = deepcopy(config)
        if remaining:
            if remaining["cost"] > 0:
                current = selected["agent"].get("cost_limit", 0)
                selected["agent"]["cost_limit"] = min(current, remaining["cost"]) if current else remaining["cost"]
            if remaining["seconds"] > 0:
                selected["agent"]["wall_time_limit_seconds"] = max(1, int(remaining["seconds"]))
        with open_agent_runtime(selected) as runtime:
            if registry := runtime.agent.tool_registry:
                send("tools_ready", names=[tool["function"]["name"] for tool in registry.definitions()])
            runtime.agent.prior_messages = history
            store = RunStore(Path(request["database"]))
            with store.track(runtime.agent, workspace=runtime.workspace, runtime_policy=runtime.policy):
                result = runtime.agent.run(task)
            send("finished", result=result, messages=runtime.agent.messages, cost=runtime.agent.cost)
            return runtime.agent

    with contextlib.redirect_stdout(sys.stderr):
        if config.get("run_mode") == "goal":
            from vera.modes.goals import drive_goal
            from vera.terminal.session import TerminalSession

            session = TerminalSession(config, Path(config["sandbox"]["workspace"]))
            session.run_mode = "goal"
            drive_goal(session, run_turn, lambda text: send("notice", text=text))
        else:
            run_turn(request["task"], request.get("history", []))


if __name__ == "__main__":
    main()
