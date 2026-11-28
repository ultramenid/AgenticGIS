"""In-process agent loop talking to the Anthropic Messages API over HTTP.

Uses the dependency-free ``AnthropicHttpClient`` (stdlib only), so it runs on a
stock QGIS Python with nothing to install. Used by both API-key and
subscription modes (they differ only in how credentials are supplied). The
model's tool calls map onto ``QgisToolkit`` via ``core.tools.dispatch``; every
QGIS operation is marshaled to the main thread by the executor. The system
prompt and tool list are prompt-cached to keep multi-turn sessions cheap.
"""

import os

from .feedback import BackendFeedback, QT_TRANSLATE_NOOP, exception_feedback
from ..core import tools as tools_mod
from .anthropic_http import AnthropicHttpClient, AnthropicHttpError
from .base import (
    AgentBackend,
    AgentEvent,
    EventType,
    _ToolCall,
    _dispatch_tools_maybe_parallel,
    agent_iteration_steps,
    append_transient_state_anthropic,
    elide_stale_tool_results,
    max_tokens_for,
    unlimited_iterations,
)
from .openai_backend import DEFAULT_SYSTEM_PROMPT  # noqa: F401 — re-export for tests
from .openai_backend import build_system_prompt


def _messages_with_cache_breakpoint(messages):
    """Return a shallow copy of ``messages`` with an ephemeral cache_control
    breakpoint on the last block of the last message.

    Lets Anthropic cache the growing conversation prefix across turns (system
    blocks and the last tool definition already carry their own breakpoints),
    so turn 2+ reads the history from cache instead of re-prefilling it. The
    input list and its message dicts are left untouched. Anthropic ignores
    breakpoints below the minimum cacheable size, so short chats are simply
    unaffected.
    """
    if not messages:
        return messages
    out = list(messages)
    last = dict(out[-1])
    content = last.get("content")
    if isinstance(content, list) and content:
        blocks = [dict(b) for b in content]
        blocks[-1] = {**blocks[-1], "cache_control": {"type": "ephemeral"}}
        last["content"] = blocks
    elif isinstance(content, str) and content:
        last["content"] = [
            {"type": "text", "text": content, "cache_control": {"type": "ephemeral"}}
        ]
    else:
        return messages
    out[-1] = last
    return out


class ApiBackend(AgentBackend):
    label = "API (Anthropic)"

    def __init__(self, config, toolkit, executor):
        super().__init__(config, toolkit, executor)
        self._cached_system_key = None
        self._cached_system_blocks = None

    # ------------------------------------------------------------------ #
    def _client_kwargs(self):
        """Resolve credentials/base_url for building an AnthropicHttpClient.

        Shared by the live-turn ``_client`` and the dedicated precompaction
        client so both use identical config/credentials.
        """
        p = self._provider()
        if p:
            api_key = self.config.get("api_key") or os.environ.get(
                p["key_env"], ""
            )
            configured_url = (
                self.config.get("api_base_url") or ""
            ).strip()
            base_url = configured_url or p["base_url"]
        else:
            api_key = self.config.get("custom_api_key") or ""
            base_url = self.config.get("custom_base_url") or None
        return {
            "api_key": api_key or None,
            "auth_token": None,  # nosec B105 — not a password, just a default null
            "base_url": base_url,
            "config": self.config,
        }

    def _client(self):
        with self._active_client_lock:
            if self._active_client is None:
                self._active_client = AnthropicHttpClient(
                    **self._client_kwargs()
                )
            return self._active_client

    def _precompact_client(self):
        """A dedicated HTTP client for background pre-compaction.

        Separate from ``self._active_client`` so a stalled compaction can never
        hold the request lock the live turn uses — the next user message would
        otherwise hang waiting for the compaction request to finish.
        """
        with self._precompact_client_lock:
            if self._precompact_client is None:
                self._precompact_client = AnthropicHttpClient(
                    **self._client_kwargs()
                )
            return self._precompact_client

    def close(self):
        with self._active_client_lock:
            client = self._active_client
            self._active_client = None
        if client is not None:
            client.close()
        with self._precompact_client_lock:
            precompact = self._precompact_client
            self._precompact_client = None
        if precompact is not None:
            precompact.close()

    def prewarm(self):
        err = self.validate()
        if err:
            return
        try:
            self._client().prewarm()
        except Exception:  # nosec B110
            pass

    def _gee_available(self):
        """Return True when the GEE plugin is available (or toolkit is absent)."""
        toolkit = getattr(self, "toolkit", None)
        if toolkit is None:
            return True  # fail-open: no toolkit means tests / unknown context
        try:
            return toolkit.gee_available()
        except Exception:  # nosec B110
            return True

    def _system_blocks(self):
        user_override = self.config.get("system_prompt")
        if user_override:
            text = user_override
        else:
            # Include the GEE suffix only when the plugin is available.
            # Cache key encodes the include_gee outcome so a session that
            # gains or loses the GEE plugin gets a fresh block.
            # Workspace state is deliberately NOT appended here — it changes
            # after most tool calls and would invalidate the prompt cache on
            # every step. It rides as a transient trailing block instead
            # (append_transient_state_anthropic in send()).
            include_gee = self._gee_available()
            text = build_system_prompt(include_gee=include_gee)
        cache_key = text
        if cache_key != self._cached_system_key:
            self._cached_system_key = cache_key
            self._cached_system_blocks = [
                {"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}
            ]
        return self._cached_system_blocks

    def _system_arg(self):
        return self._system_blocks()

    def _tool_list(self):
        include_gee = self._gee_available()
        cache_valid = (
            self._cached_tool_list is not None
            and getattr(self, "_cached_tool_list_gee", None) == include_gee
        )
        if not cache_valid:
            tool_list = tools_mod.anthropic_tool_list(include_gee=include_gee)
            if tool_list:
                tool_list[-1] = {
                    **tool_list[-1],
                    "cache_control": {"type": "ephemeral"},
                }
            self._cached_tool_list = tool_list
            self._cached_tool_list_gee = include_gee
        return self._cached_tool_list

    # ------------------------------------------------------------------ #
    def send(self, message, history, emit, should_stop):
        err = self.validate()
        if err:
            emit(AgentEvent(EventType.ERROR, {"error": err}))
            return history

        client = self._client()
        model = self.config.get("model")
        max_iters = self.config.get("max_iterations")

        messages = list(history)
        # Fix A1: elide stale tool-result payloads before sending.
        messages = elide_stale_tool_results(messages)
        messages.append({"role": "user", "content": message})

        is_unlimited = unlimited_iterations(max_iters)
        for _ in agent_iteration_steps(max_iters):
            if should_stop():
                emit(
                    AgentEvent(
                        EventType.THINKING, {"text": BackendFeedback(QT_TRANSLATE_NOOP("BackendFeedback", "Stopped."))}
                    )
                )
                emit(AgentEvent(EventType.DONE))
                return self._finalize_cancelled_messages(messages)

            # Pre-flight context-size guard: compact before streaming if the
            # conversation exceeds the model's window. Raises a clear error
            # rather than sending an over-long request that will 400.
            try:
                messages = self._check_and_compact(
                    messages, model, emit, should_stop
                )
            except Exception as exc:  # noqa: BLE001
                emit(AgentEvent(EventType.ERROR, {"error": exception_feedback(exc)}))
                return messages

            try:
                content, stop_reason = client.stream_message(
                    model=model,
                    max_tokens=max_tokens_for(model),
                    system=self._system_blocks(),
                    tools=self._tool_list(),
                    # Breakpoint first (on the stable history tail), THEN the
                    # transient state block — so the cache write never covers
                    # the part that changes every step.
                    messages=append_transient_state_anthropic(
                        _messages_with_cache_breakpoint(messages),
                        self._state_text(),
                    ),
                    on_text=lambda t: emit(AgentEvent(EventType.TEXT, {"text": t})),
                    should_stop=should_stop,
                    on_connecting=lambda: emit(AgentEvent(EventType.CONNECTING)),
                )
            except AnthropicHttpError as exc:
                emit(AgentEvent(EventType.ERROR, {"error": exception_feedback(exc)}))
                return self._finalize_cancelled_messages(messages)
            except Exception as exc:  # noqa: BLE001
                emit(
                    AgentEvent(
                        EventType.ERROR, {"error": exception_feedback(exc, include_type=True)}
                    )
                )
                return self._finalize_cancelled_messages(messages)

            tool_uses = [b for b in content if b.get("type") == "tool_use"]

            # CRITICAL: detect truncated output before saving dangling tool
            # calls. On Anthropic, a truncated tool_use has input={} (the JSON
            # fallback), so dispatching it would run a tool with empty args.
            # Mirror the OpenAI backend's finish_reason=="length" guard.
            if stop_reason == "max_tokens" and tool_uses:
                emit(AgentEvent(EventType.THINKING, {
                    "text": BackendFeedback(
                        QT_TRANSLATE_NOOP(
                            "BackendFeedback",
                            "Response truncated mid-tool-call (max_tokens reached). "
                            "Asking model to retry with complete arguments."
                        )
                    )
                }))
                messages.append({
                    "role": "user",
                    "content": (
                        "Your previous response was truncated because it reached "
                        "the max_tokens output limit. The tool calls you started "
                        "were not executed. Please re-emit your tool calls with "
                        "complete arguments, or break the task into smaller steps."
                    ),
                })
                continue

            messages.append({"role": "assistant", "content": content})

            if not tool_uses:
                emit(AgentEvent(EventType.DONE))
                return messages

            # Fix A3: run background-safe tool batches in parallel.
            def _build_anthropic_result(tc, payload, is_error):
                return {
                    "type": "tool_result",
                    "tool_use_id": tc._raw["id"],
                    "content": payload,
                    "is_error": is_error,
                }

            wrapped = [_ToolCall(tu["name"], tu["input"], tu) for tu in tool_uses]
            tool_results, stopped, _cancelled = _dispatch_tools_maybe_parallel(
                self.toolkit, self.executor, wrapped, emit, should_stop,
                _build_anthropic_result,
            )
            if stopped:
                emit(AgentEvent(EventType.DONE))
                return self._finalize_cancelled_messages(messages)
            messages.append({"role": "user", "content": tool_results})

        else:
            if is_unlimited:
                return messages
            emit(
                AgentEvent(
                    EventType.THINKING,
                    {
                        "text": BackendFeedback(
                            QT_TRANSLATE_NOOP("BackendFeedback", "Reached max {count} iterations."), count=max_iters
                        )
                    },
                )
            )
            emit(AgentEvent(EventType.DONE))
        return messages

    # ------------------------------------------------------------------ #
    @staticmethod
    def _dangling_tool_use_ids(messages):
        """Return tool_use_ids from the last assistant message that have no
        matching tool_result block appended afterwards.

        Anthropic requires a tool_result for every tool_use; a partial
        assistant message left behind by a cancel would otherwise 400 the
        next turn.
        """
        if not messages:
            return []
        last = messages[-1]
        if last.get("role") != "assistant":
            return []
        content = last.get("content")
        if not isinstance(content, list):
            return []
        tool_use_ids = [
            b.get("id")
            for b in content
            if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id")
        ]
        if not tool_use_ids:
            return []
        answered = set()
        for msg in messages:
            if msg.get("role") != "user":
                continue
            blocks = msg.get("content")
            if not isinstance(blocks, list):
                continue
            for b in blocks:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    tid = b.get("tool_use_id")
                    if tid:
                        answered.add(tid)
        return [tid for tid in tool_use_ids if tid not in answered]

    def _finalize_cancelled_messages(self, messages):
        """Append synthetic tool_result blocks for any dangling tool_use on the
        last assistant message, so the next turn doesn't 400.

        Called from every early-return path in ``send`` (cancel/stop/error).
        Returns ``messages`` (possibly with an extra user-role carrier message
        holding the synthetic results). Preserves the assistant message.
        """
        dangling = self._dangling_tool_use_ids(messages)
        if not dangling:
            return messages
        synthetic = [
            {
                "type": "tool_result",
                "tool_use_id": tid,
                "content": "Cancelled by user.",
                "is_error": True,
            }
            for tid in dangling
        ]
        messages = list(messages)
        messages.append({"role": "user", "content": synthetic})
        return messages
