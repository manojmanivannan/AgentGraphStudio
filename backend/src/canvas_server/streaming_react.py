import json
import logging
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, cast

import dspy
import mlflow
from dspy.adapters.types.tool import Tool
from dspy.utils.exceptions import ContextWindowExceededError
from mlflow.entities import LiveSpan

from canvas_server.config import settings
from canvas_server.events import EventCallback, EventPayload
from canvas_server.exceptions import RunAbortedError
from canvas_server.mcp_redaction import redact_mcp_text

logger = logging.getLogger("canvas_server.streaming_react")

REACT_ITERATION_SPAN_TYPE = "STEP"


@contextmanager
def iteration_span(iteration: int) -> Iterator[LiveSpan | None]:
    """Open a span named ``react: iteration <n>`` around one ReAct iteration.

    DSPy autolog only emits generic span names (``Predict.forward``,
    ``LM.__call__``), so wrapping each ReAct iteration gives the trace a
    readable per-iteration structure.

    Best-effort: yields ``None`` when MLflow is disabled or unavailable and
    never raises for tracing failures — only exceptions raised by the caller's
    body propagate.

    Args:
        iteration: 1-based iteration number within the ReAct loop.
    """
    if not settings.mlflow_enabled:
        yield None
        return

    try:
        span_cm = mlflow.start_span(
            name=f"react: iteration {iteration}",
            span_type=REACT_ITERATION_SPAN_TYPE,
        )
    except Exception:
        logger.debug(
            "MLflow tracing unavailable; skipping ReAct iteration span %d",
            iteration,
        )
        yield None
        return

    with span_cm as span:
        yield span


def set_span_attributes(span: LiveSpan | None, attributes: dict[str, Any]) -> None:
    """Best-effort attribute update on an MLflow span; never raises."""
    if span is None:
        return
    try:
        span.set_attributes(attributes)
    except Exception:
        logger.debug("Failed to set MLflow span attributes", exc_info=True)


class StreamingReAct(dspy.Module):
    """A DSPy agent that emits events at each iteration of the ReAct loop.

    This class runs a ReAct loop to stream intermediate steps
    (thoughts, tool starts, tool results) back to the UI in real-time. It also
    handles Human-in-the-Loop (HITL) tool approvals by pausing execution until
    a client response is received.

    Args:
        signature: The DSPy signature defining the inputs and outputs.
        tools: A list of callable tools available to the agent.
        max_iters (int, optional): Maximum number of ReAct loop iterations. Defaults to 10.
    """

    def __init__(
        self,
        signature: type[dspy.Signature],
        tools: list[Callable[..., Any]],
        max_iters: int = 10,
    ) -> None:
        super().__init__()
        self.max_iters = max_iters
        self.tools = {
            tool.name: tool
            for tool in (t if isinstance(t, Tool) else Tool(t) for t in tools)
        }
        inputs = dict(signature.input_fields)
        outputs = dict(signature.output_fields)
        tool_descriptions = "\n".join(str(tool) for tool in self.tools.values())
        instructions = (
            f"{signature.instructions}\n"
            "Reason step by step and choose one tool at a time. "
            "Use finish when ready to produce the final answer. "
            f"Available tools:\n{tool_descriptions}"
        )
        signature_factory = cast(Any, dspy.Signature)
        react_signature = (
            signature_factory(inputs, instructions)
            .append("trajectory", dspy.InputField(), type_=str)
            .append("next_thought", dspy.OutputField(), type_=str)
            .append("next_tool_name", dspy.OutputField(), type_=str)
            .append("next_tool_args", dspy.OutputField(), type_=dict[str, Any])
        )
        extract_signature = signature_factory(
            {**inputs, **outputs}, str(signature.instructions)
        ).append("trajectory", dspy.InputField(), type_=str)
        self.react = dspy.Predict(react_signature)
        self.extract = dspy.ChainOfThought(extract_signature)
        self._event_callbacks: list[EventCallback] = []

    async def _async_call_with_potential_trajectory_truncation(
        self, module: Any, trajectory: dict[str, Any], **input_args: Any
    ) -> Any:
        remaining = dict(trajectory)
        for attempt in range(3):
            try:
                return await module.acall(
                    **input_args, trajectory=json.dumps(remaining, default=str)
                )
            except ContextWindowExceededError:
                if attempt == 2 or len(remaining) <= 4:
                    raise
                for key in list(remaining)[:4]:
                    remaining.pop(key)
        raise RuntimeError("Unable to process trajectory")

    def on_event(self, callback: EventCallback) -> None:
        """Registers a callback function to receive streaming events.

        Args:
            callback: An async callable that accepts a single dictionary
                representing the event payload.
        """
        self._event_callbacks.append(callback)

    async def _emit(self, event: EventPayload):
        """Emits an event to all registered callbacks.

        Args:
            event (dict): The event payload to emit.

        Raises:
            RunAbortedError: If the run is aborted via the UI.
        """
        for cb in self._event_callbacks:
            try:
                await cb(event)
            except RunAbortedError:
                raise
            except Exception:
                logger.exception("Event callback failed")

    async def aforward(self, **input_args: Any) -> dspy.Prediction:
        """Executes the asynchronous ReAct loop.

        This method overrides the default DSPy `aforward` to inject event emission
        and handle tool approval workflows.

        Args:
            **input_args: Keyword arguments representing the inputs to the agent
                (e.g., user_request, history). `get_client_response` can also be
                passed here to support HITL tool approvals.

        Returns:
            dspy.Prediction: The final prediction containing the result and trajectory.

        Raises:
            RunAbortedError: If the run is cooperatively aborted.
        """
        trajectory = {}
        max_iters = input_args.pop("max_iters", self.max_iters)

        # Extract the client response callback, used to block and wait for UI approval
        get_client_response = input_args.pop("get_client_response", None)

        for idx in range(max_iters):
            with iteration_span(idx + 1) as span:
                pred = await self._async_call_with_potential_trajectory_truncation(
                    self.react, trajectory, **input_args
                )

                trajectory[f"thought_{idx}"] = pred.next_thought
                trajectory[f"tool_name_{idx}"] = pred.next_tool_name
                trajectory[f"tool_args_{idx}"] = pred.next_tool_args

                await self._emit({"type": "thought", "content": pred.next_thought})

                if pred.next_tool_name == "finish":
                    break

                # This iteration invokes a tool — label the span with its name.
                set_span_attributes(span, {"tool": pred.next_tool_name})

                tool_input = pred.next_tool_args if isinstance(pred.next_tool_args, dict) else {}

                await self._emit(
                    {"type": "tool_start", "tool": pred.next_tool_name, "input": tool_input}
                )

                # Look the tool up guarded: the LLM may select a tool name that
                # is unknown or was renamed (e.g. MCP servers with exotic
                # names). Convert that to a standard execution-error
                # observation instead of raising out of the loop. The guarded
                # reference also serves the invocation below, so no unguarded
                # ``self.tools[name]`` lookup remains.
                tool_obj = self.tools.get(pred.next_tool_name)
                if tool_obj is None:
                    observation = (
                        f"Execution error in {pred.next_tool_name}: "
                        f"Unknown tool {pred.next_tool_name!r} "
                        "(it is not registered; pick one of the available tools)"
                    )
                    logger.warning("ReAct loop selected unknown tool %r", pred.next_tool_name)
                    trajectory[f"observation_{idx}"] = observation
                    await self._emit(
                        {
                            "type": "tool_result",
                            "tool": pred.next_tool_name,
                            "input": tool_input,
                            "output": str(observation),
                        }
                    )
                    continue
                original_fn = getattr(tool_obj, "func", getattr(tool_obj, "fn", tool_obj))
                requires_approval = getattr(original_fn, "requires_approval", False)
                tool_node_id = getattr(original_fn, "node_id", None)

                approved = True
                denial_observation = None
                if requires_approval:
                    if get_client_response:
                        request_id = str(uuid.uuid4())
                        await self._emit({
                            "type": "tool_approval_request",
                            "request_id": request_id,
                            "tool": pred.next_tool_name,
                            "args": pred.next_tool_args,
                            "node_id": str(tool_node_id) if tool_node_id else None,
                        })
                        try:
                            # Block execution and wait for the client to approve or deny via websocket
                            res = await get_client_response(request_id, "tool_approval_response")
                            approved = res.get("approved", False)
                        except RunAbortedError:
                            raise
                        except Exception:
                            approved = False
                    elif getattr(original_fn, "mcp_origin", False):
                        # Spec §5.3 (ticket #140): an MCP tool requiring
                        # approval MUST NOT silently execute when no
                        # client-response callback is wired (e.g. runs
                        # without a UI). Block at call time with an
                        # observation naming the tool — silent execution is
                        # forbidden for networked remote tools. In-canvas
                        # author tools keep their pre-#140 no-callback
                        # posture (approved default) — deliberate choice,
                        # see docs/adr/0009-mcp-client-tool-integration.md.
                        approved = False
                        denial_observation = (
                            f"Execution blocked: tool '{pred.next_tool_name}' "
                            "requires approval, but this run has no wired "
                            "approval client. The tool was not executed; "
                            "pick another tool or ask the user to connect "
                            "a client that can approve."

                        )

                if not approved:
                    observation = (
                        denial_observation
                        if denial_observation is not None
                        else "Tool execution denied by user."
                    )
                    trajectory[f"observation_{idx}"] = observation
                    await self._emit(
                        {
                            "type": "tool_result",
                            "tool": pred.next_tool_name,
                            "input": tool_input,
                            "output": str(observation),
                        }
                    )
                    continue

                try:
                    # Execute the actual tool function
                    observation = await tool_obj.acall(
                        **pred.next_tool_args
                    )
                    # Tools may frame their own raw result structure (MCP
                    # content blocks, ticket #138): persist it on the
                    # existing tool_result payload — no new event types.
                    raw_content = getattr(original_fn, "last_raw_content_blocks", None)
                except RunAbortedError:
                    raise
                except Exception as err:
                    # Catch tool execution failures (e.g. syntax errors, timeouts) and feed them
                    # back to the LLM as an observation so it can attempt to correct the error.
                    # The exception text feeds MLflow autolog trajectories as
                    # well as the tool_result event, so it passes the MCP
                    # redaction pass (spec §5.4, ticket #140).
                    observation = redact_mcp_text(
                        f"Execution error in {pred.next_tool_name}: {err}"
                    )
                    raw_content = None
                    logger.exception("Tool call failed")

                trajectory[f"observation_{idx}"] = observation

                tool_result_event = {
                    "type": "tool_result",
                    "tool": pred.next_tool_name,
                    "input": tool_input,
                    "output": str(observation),
                }
                if raw_content is not None:
                    tool_result_event["raw_content"] = raw_content
                await self._emit(tool_result_event)

        # Extract the final answer based on the accumulated trajectory
        extract = await self._async_call_with_potential_trajectory_truncation(
            self.extract, trajectory, **input_args
        )

        return dspy.Prediction(trajectory=trajectory, **extract)
