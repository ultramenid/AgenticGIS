"""Minimal OpenAI-compatible Chat Completions client on the Python stdlib.

Supports streaming (SSE) and tool-calling so the same tool-use loop in
``api_backend.py`` works whether the wire format is Anthropic or OpenAI.

Reliability hardening
---------------------
* Streaming uses a reusable ``http.client`` connection to avoid repeated
  DNS, TCP, and TLS setup across turns and tool loops.
* Mid-stream ``read()`` errors are caught and the loop exits cleanly,
  preserving any text already collected.
* Token budget guard prevents runaway streams from holding the worker
  indefinitely.
"""

import http.client
import json
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from .feedback import BackendFeedback, QT_TRANSLATE_NOOP
from ..core.dev_logging import log_event


class OpenAIHttpError(Exception):
    pass


def _safe_urlopen(request, **kwargs):
    """Wrap ``urllib.request.urlopen`` and reject non-HTTP(S) schemes.

    This prevents accidental ``file:/`` or custom-scheme access when
    user-provided URLs reach the HTTP layer (Bandit B310).
    """
    url = request.full_url if hasattr(request, "full_url") else str(request)
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise urllib.error.URLError(
            f"Refusing to open non-HTTP(S) URL: {parsed.scheme}://{parsed.netloc}"
        )
    return urllib.request.urlopen(request, **kwargs)  # nosec B310


# Default per-stream timeout. Bounded so a stalled SSE cannot hold the
# worker thread forever; long enough to absorb legitimate long-tail
# completion requests.
DEFAULT_TIMEOUT = 120.0


def _is_reasoning_model(model_name):
    """Return True for OpenAI o1/o3/o4 (and other "reasoning") chat models.

    These models reject ``max_tokens``, ``temperature`` and ``top_p`` and
    require ``max_completion_tokens`` instead. The substring checks mirror
    the model-family detection in ``base.py`` (specific prefixes such as
    ``o4`` checked before the broader ``o1``/``o3``), and also catch any
    model whose name advertises "reasoning".
    """
    if not model_name:
        return False
    name = model_name.lower()
    if "reasoning" in name:
        return True
    # Match prefixes; ``o1``, ``o3``, ``o4`` (e.g. "o4-mini", "o3", "o1-preview").
    for prefix in ("o4", "o1", "o3"):
        if name.startswith(prefix):
            return True
    return False


def _looks_like_ollama(base_url):
    """Return True when *base_url* points at a local Ollama instance.

    Matches:
    * host is localhost / 127.0.0.1 / 0.0.0.0 with port 11434, OR
    * the URL string contains "ollama" (case-insensitive).
    """
    lower = base_url.lower()
    if "ollama" in lower:
        return True
    try:
        parsed = urllib.parse.urlparse(base_url)
        if parsed.port == 11434 and parsed.hostname in (
            "localhost", "127.0.0.1", "0.0.0.0"  # nosec B104 — checking for localhost/Ollama, not binding
        ):
            return True
    except Exception:  # nosec B110 — defensive; malformed URLs are handled elsewhere
        pass
    return False


def _looks_like_openrouter_claude(base_url, model):
    """Return True when the request targets OpenRouter *and* a Claude model.

    OpenRouter: URL contains "openrouter" (case-insensitive).
    Claude model: model name contains "claude" or "anthropic" (case-insensitive).
    """
    if "openrouter" not in base_url.lower():
        return False
    m = model.lower()
    return "claude" in m or "anthropic" in m


class OpenAIHttpClient:
    def __init__(self, api_key=None, base_url=None, extra_headers=None, org=None,
                 timeout=DEFAULT_TIMEOUT):
        self.api_key = api_key
        self.base_url = (base_url or "https://api.openai.com/v1").rstrip("/")
        self.extra_headers = extra_headers or {}
        self.org = org
        self.timeout = timeout
        self._parsed_base_url = self._parse_base_url(self.base_url)
        self._conn = None
        self._conn_lock = threading.Lock()
        self._request_lock = threading.Lock()
        self._active_response = None
        self._active_connection = None
        self._active_lock = threading.Lock()
        self._cancel_requested = False

    @staticmethod
    def _parse_base_url(base_url):
        parsed = urllib.parse.urlparse(base_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(
                BackendFeedback(QT_TRANSLATE_NOOP("BackendFeedback", "OpenAI base URL must be an absolute HTTP(S) URL"))
            )
        if parsed.query or parsed.fragment:
            raise ValueError(
                BackendFeedback(
                    QT_TRANSLATE_NOOP("BackendFeedback", "OpenAI base URL must not contain a query or fragment")
                )
            )
        return parsed

    def _chat_path(self):
        """Append ``/chat/completions`` to the base URL's path as given.

        No ``/v1`` is inserted or guessed — the base URL (built-in provider
        default or user-entered) must already include any version segment
        the server requires (e.g. ``https://api.openai.com/v1``).
        """
        path = (self._parsed_base_url.path or "").rstrip("/")
        if path.endswith("/chat/completions"):
            return path
        return f"{path}/chat/completions"

    def _ensure_conn(self, timeout):
        """Return a live connection, creating one if necessary.

        Returns ``(connection, is_new)`` where *is_new* is ``True`` when a
        fresh TCP+TLS handshake was just performed (so the caller can surface
        a "Connecting…" UI state).
        """
        with self._conn_lock:
            if self._conn is not None:
                try:
                    self._conn.sock.getpeername()
                except Exception:
                    try:
                        self._conn.close()
                    except Exception:  # nosec B110
                        pass
                    self._conn = None
            is_new = self._conn is None
            if is_new:
                parsed = self._parsed_base_url
                connection_class = (
                    http.client.HTTPSConnection
                    if parsed.scheme == "https"
                    else http.client.HTTPConnection
                )
                self._conn = connection_class(
                    parsed.hostname,
                    port=parsed.port,
                    timeout=timeout,
                )
            return self._conn, is_new

    def _close_conn(self):
        with self._conn_lock:
            connection = self._conn
            self._conn = None
        if connection is not None:
            try:
                connection.close()
            except Exception:  # nosec B110
                pass

    def prewarm(self, timeout=10):
        """Eagerly perform the TCP+TLS handshake without sending a request.

        Hides the handshake latency from the user's perceived time-to-first-
        token. Establishes the socket only when no live connection exists, so
        it never clobbers an in-flight connection. Never raises.
        """
        with self._conn_lock:
            if self._conn is not None and getattr(self._conn, "sock", None) is not None:
                return
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:  # nosec B110
                    pass
                self._conn = None
            parsed = self._parsed_base_url
            connection_class = (
                http.client.HTTPSConnection
                if parsed.scheme == "https"
                else http.client.HTTPConnection
            )
            conn = connection_class(
                parsed.hostname,
                port=parsed.port,
                timeout=timeout,
            )
            try:
                conn.connect()
                self._conn = conn
            except Exception:  # nosec B110
                try:
                    conn.close()
                except Exception:  # nosec B110
                    pass

    def _headers(self):
        headers = {"content-type": "application/json"}
        if self.api_key:  # keyless local servers: don't send "Bearer None"
            headers["authorization"] = f"Bearer {self.api_key}"
        if self.org:
            headers["openai-organization"] = self.org
        headers.update(self.extra_headers)
        return headers

    def list_models(self, timeout=15):
        """GET ``{base_url}/models``. Doubles as a connection test.

        Returns ``(sorted_model_ids, None)`` on success or
        ``([], error_message)`` on failure (the message explains why, e.g.
        ``HTTP 401`` for a bad key). No ``/v1`` is guessed or inserted — the
        base URL must already include any version segment the server needs.
        """
        request = urllib.request.Request(
            f"{self.base_url}/models", headers=self._headers(), method="GET"
        )
        try:
            response = _safe_urlopen(request, timeout=timeout)  # nosec B310
            body = response.read().decode("utf-8", "replace")
            data = json.loads(body)
            items = data.get("data") if isinstance(data, dict) else data
            models = []
            for it in items or []:
                if isinstance(it, dict) and it.get("id"):
                    models.append(it["id"])
                elif isinstance(it, str):
                    models.append(it)
            return sorted(set(models)), None
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode("utf-8", "replace")
            except Exception:
                detail = ""
            err = f"HTTP {exc.code}: {detail[:300]}" if detail else f"HTTP {exc.code}"
            return [], err
        except urllib.error.URLError as exc:
            return [], BackendFeedback(
                QT_TRANSLATE_NOOP("BackendFeedback", "Connection error: {detail}"), detail=exc.reason
            )
        except Exception as exc:  # noqa: BLE001
            return [], f"{type(exc).__name__}: {exc}"

    def stream_message(self, model, max_tokens, system, tools, messages,
                       on_text, should_stop, timeout=None,
                       on_connecting=None, temperature=None, top_p=None):
        """POST /v1/chat/completions with stream=True.

        Calls ``on_text(str)`` for each text delta. Returns
        ``(content_blocks, finish_reason)`` where blocks are a clean list
        suitable for replaying as an assistant message (text + tool_use).
        Closes the response on ``should_stop()`` so a half-closed SSE
        cannot leave the worker blocked.
        """
        effective_timeout = self.timeout if timeout is None else timeout
        cache_system = _looks_like_openrouter_claude(self.base_url, model)
        reasoning = _is_reasoning_model(model)
        payload = {
            "model": model,
            "messages": self._build_messages(system, messages,
                                             cache_system=cache_system),
            "tools": tools,
            "tool_choice": "auto",
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if reasoning:
            # o1/o3/o4 reasoning models reject ``max_tokens`` (and
            # ``temperature``/``top_p``) with a hard HTTP 400; they require
            # ``max_completion_tokens`` instead.
            payload["max_completion_tokens"] = max_tokens
        else:
            payload["max_tokens"] = max_tokens
            if temperature is not None:
                payload["temperature"] = temperature
            if top_p is not None:
                payload["top_p"] = top_p
        # B1 — Ollama keep_alive: prevent the model from being unloaded between
        # turns.  Only sent to Ollama endpoints; strict providers reject unknown
        # fields.
        if _looks_like_ollama(self.base_url):
            payload["keep_alive"] = "30m"
        data = json.dumps(payload).encode("utf-8")
        log_event(
            "transport.request_serialized",
            transport="openai",
            bytes=len(data),
            model=model,
        )

        headers = self._headers()
        headers["Content-Length"] = str(len(data))

        with self._active_lock:
            self._cancel_requested = False

        with self._request_lock:
            response = self._open_stream(
                data, headers, effective_timeout,
                on_connecting=on_connecting,
            )
            text_parts = []
            tool_calls = {}
            finish_reason = None
            stopped = False
            first_event_logged = False
            first_text_logged = False
            last_cache_logged = None
            stream_error = False
            done_received = False
            stalled = False
            last_activity = time.monotonic()

            try:
                while True:
                    if should_stop():
                        stopped = True
                        break
                    # Inactivity guard: a stream that keeps the socket alive
                    # (e.g. SSE heartbeats) but sends no real data would
                    # otherwise hang forever. Bail out after the timeout with
                    # no new server data.
                    if time.monotonic() - last_activity > effective_timeout:
                        stalled = True
                        stream_error = True
                        log_event(
                            "transport.stream_stalled",
                            transport="openai",
                            idle_s=round(time.monotonic() - last_activity, 1),
                        )
                        break
                    try:
                        raw = response.readline()
                    except (http.client.HTTPException, OSError, TimeoutError):
                        stream_error = True
                        break
                    if not raw:
                        break
                    try:
                        line = raw.decode("utf-8", "replace").strip()
                    except Exception:
                        stream_error = True
                        break
                    if done_received:
                        continue
                    if not line or not line.startswith("data:"):
                        continue
                    data_text = line[len("data:"):].strip()
                    if data_text == "[DONE]":
                        done_received = True
                        continue
                    if not data_text:
                        continue
                    try:
                        event = json.loads(data_text)
                    except json.JSONDecodeError:
                        continue
                    # Real server data arrived — reset the inactivity timer.
                    last_activity = time.monotonic()
                    if not first_event_logged:
                        log_event(
                            "transport.first_stream_event",
                            transport="openai",
                        )
                        first_event_logged = True
                    last_cache_logged = self._log_cache_usage(event, last_cache_logged)
                    choices = event.get("choices") or [{}]
                    choice = choices[0]
                    delta = choice.get("delta", {})
                    if choice.get("finish_reason"):
                        finish_reason = choice["finish_reason"]

                    token = delta.get("content")
                    if token:
                        if not first_text_logged:
                            log_event(
                                "transport.first_text",
                                transport="openai",
                            )
                            first_text_logged = True
                        text_parts.append(token)
                        try:
                            on_text(token)
                        except Exception:  # nosec B110
                            pass

                    for tcd in (delta.get("tool_calls") or []):
                        idx = tcd.get("index", 0)
                        if idx not in tool_calls:
                            tool_calls[idx] = {
                                "id": tcd.get("id", ""),
                                "type": tcd.get("type", "function"),
                                "function": {"name": "", "arguments": ""},
                            }
                        fn = tcd.get("function", {})
                        if fn.get("name"):
                            tool_calls[idx]["function"]["name"] = fn["name"]
                        if fn.get("arguments"):
                            tool_calls[idx]["function"]["arguments"] += fn[
                                "arguments"
                            ]
            finally:
                try:
                    response.close()
                except Exception:  # nosec B110
                    pass
                with self._active_lock:
                    cancelled = self._cancel_requested
                    if self._active_response is response:
                        self._active_response = None
                    self._active_connection = None
                if stopped or cancelled or stream_error:
                    self._close_conn()

        # A stall/transport error that produced nothing usable would otherwise
        # end the turn silently (the dock keeps showing "Preparing answer…").
        # Surface it so the agent loop emits a visible error the user can act on.
        if (
            (stalled or stream_error)
            and not done_received
            and not stopped
            and not cancelled
            and not text_parts
            and not tool_calls
        ):
            raise OpenAIHttpError(
                BackendFeedback(
                    QT_TRANSLATE_NOOP(
                        "BackendFeedback",
                        "The model stopped sending data mid-stream (no response for "
                        "~{seconds}s). The endpoint may be slow or "
                        "overloaded — try again, or switch model in Settings."
                    ),
                    seconds=int(effective_timeout),
                )
            )

        blocks = []
        if text_parts:
            blocks.append({"type": "text", "text": "".join(text_parts)})
        for idx in sorted(tool_calls):
            tc = tool_calls[idx]
            raw_args = tc["function"].get("arguments", "")
            try:
                parsed = json.loads(raw_args) if raw_args else {}
            except json.JSONDecodeError:
                # Return an honest error instead of silently replacing with {}.
                # The model needs to know its output was corrupted/truncated.
                parsed = {
                    "_parse_error": (
                        "Tool arguments could not be parsed as JSON — likely truncated. "
                        f"Raw: {raw_args[:200]!r}"
                    ),
                }
            blocks.append({
                "type": "tool_use",
                "id": tc.get("id", ""),
                "name": tc["function"].get("name", ""),
                "input": parsed,
                # Always carry the raw arguments string alongside the parsed
                # input so the backend can detect/handle malformed args itself
                # (it re-parses the arguments separately) instead of crashing
                # on a truncated JSON payload. A missing/empty raw_args is
                # normalised to a valid JSON object string.
                "raw_arguments": raw_args if raw_args else "{}",
            })

        if stopped or cancelled:
            # The caller checks finish_reason; force a non-tool finish so
            # the agent loop ends the turn rather than waiting for a
            # completion the user already cancelled.
            finish_reason = "stop"

        return blocks, finish_reason

    def _open_stream(self, data, headers, timeout, on_connecting=None):
        # Transient HTTP status codes that are worth retrying with backoff.
        # 429 (rate limited), 500/502/503/504 (server/gateway errors).
        # 400/401/403/404/422 are permanent client errors — never retry.
        _RETRY_STATUSES = (429, 500, 502, 503, 504)
        _MAX_ATTEMPTS = 3
        last_error = None
        for attempt in range(_MAX_ATTEMPTS):
            connection, is_new = self._ensure_conn(timeout)
            if is_new and on_connecting:
                try:
                    on_connecting()
                except Exception:  # nosec B110
                    pass
            with self._active_lock:
                self._active_connection = connection
                cancelled = self._cancel_requested
            if cancelled:
                self._close_conn()
                return _CancelledResponse()
            try:
                connection.request(
                    "POST",
                    self._chat_path(),
                    body=data,
                    headers=headers,
                )
                response = connection.getresponse()
            except (OSError, http.client.HTTPException, socket.timeout) as exc:
                last_error = exc
                with self._active_lock:
                    self._active_connection = None
                    cancelled = self._cancel_requested
                self._close_conn()
                if cancelled:
                    return _CancelledResponse()
                # Connection-level failure: retry once with backoff, then
                # surface the error. The original stale-connection retry
                # (now folded into this loop) handles TCP resets on connect.
                if attempt < _MAX_ATTEMPTS - 1:
                    log_event(
                        "transport.http_retry",
                        attempt=attempt + 1,
                        status="conn_error",
                    )
                    time.sleep(1.0 * (2 ** attempt))
                    continue
                raise OpenAIHttpError(
                    BackendFeedback(QT_TRANSLATE_NOOP("BackendFeedback", "Connection error: {detail}"), detail=exc)
                ) from exc

            with self._active_lock:
                self._active_response = response
                if self._cancel_requested:
                    self._active_response = None
                    try:
                        response.close()
                    except Exception:  # nosec B110
                        pass
                    self._close_conn()
                    return _CancelledResponse()
            log_event(
                "transport.headers",
                transport="openai",
                status=response.status,
            )
            if response.status >= 400:
                try:
                    detail = response.read(600).decode("utf-8", "replace")
                except Exception:
                    detail = ""
                try:
                    response.close()
                except Exception:  # nosec B110
                    pass
                with self._active_lock:
                    if self._active_response is response:
                        self._active_response = None
                    if self._active_connection is connection:
                        self._active_connection = None
                self._close_conn()
                status = response.status
                if status in _RETRY_STATUSES and attempt < _MAX_ATTEMPTS - 1:
                    # Honor Retry-After for 429 if the server provided it
                    # (parsed as integer seconds); otherwise exponential
                    # backoff (1s, 2s, 4s).
                    retry_after = None
                    for key, val in response.getheaders():
                        if key.lower() == "retry-after":
                            try:
                                retry_after = int(val)
                            except (ValueError, TypeError):
                                retry_after = None
                            break
                    if retry_after is not None and retry_after >= 0:
                        delay = retry_after
                    else:
                        delay = 1.0 * (2 ** attempt)
                    log_event(
                        "transport.http_retry",
                        attempt=attempt + 1,
                        status=status,
                        delay_s=delay,
                    )
                    time.sleep(delay)
                    continue
                raise OpenAIHttpError(
                    f"HTTP {status}: {detail[:600]}"
                )
            # Bound the streaming read so a silent socket cannot block the
            # worker forever; the read loop re-checks should_stop / stall.
            try:
                sock = getattr(connection, "sock", None)
                if sock is not None:
                    sock.settimeout(timeout)
            except OSError:  # nosec B110
                pass
            return response
        raise OpenAIHttpError(
            BackendFeedback(QT_TRANSLATE_NOOP("BackendFeedback", "Connection error: {detail}"), detail=last_error)
        )

    @staticmethod
    def _log_cache_usage(event, last_logged=None):
        """Log cached-token usage, deduped per stream.

        Some providers attach ``usage`` to every chunk; logging each one
        writes a file line per token, which is pure overhead. Returns the
        value to pass back in as ``last_logged`` on the next chunk.
        """
        usage = event.get("usage")
        if not isinstance(usage, dict):
            return last_logged
        details = usage.get("prompt_tokens_details") or usage.get(
            "input_tokens_details"
        )
        if isinstance(details, dict) and "cached_tokens" in details:
            cached = details.get("cached_tokens")
            if cached != last_logged:
                log_event(
                    "transport.cache_usage",
                    transport="openai",
                    cached_tokens=cached,
                )
            return cached
        return last_logged

    def cancel_current_request(self):
        """Best-effort cancellation of the active streaming response."""
        with self._active_lock:
            self._cancel_requested = True
            response = self._active_response
            connection = self._active_connection
        for active in (response, connection):
            if active is not None:
                try:
                    active.close()
                except Exception:  # nosec B110
                    pass
        self._close_conn()

    def close(self):
        """Close the active response and reusable connection."""
        self.cancel_current_request()

    @staticmethod
    def _build_messages(system, messages, cache_system=False):
        """Convert our internal message list to OpenAI Chat Completions shape.

        Internal messages are the same shape as Anthropic: role + content
        with optional tool_use / tool_result blocks. We map them to OpenAI
        roles (system, user, assistant, tool).

        When *cache_system* is True the system message content is wrapped in
        parts form with ``cache_control`` so that OpenRouter can forward
        Anthropic-style prompt caching for Claude models.  All other providers
        receive a plain string and byte-identical behaviour to before.
        """
        out = []
        if system:
            if cache_system:
                # B2 — OpenRouter prompt caching: wrap system string in parts so
                # OpenRouter forwards cache_control to the Anthropic backend.
                system_content = [
                    {"type": "text", "text": system,
                     "cache_control": {"type": "ephemeral"}}
                ]
            else:
                system_content = system
            out.append({"role": "system", "content": system_content})
        for m in messages:
            role = m.get("role", "user")
            content = m.get("content", "")
            if role == "user":
                out.append({"role": "user", "content": content})
            elif role == "assistant":
                tool_calls = m.get("tool_calls")
                assistant_msg = {
                    "role": "assistant",
                    "content": content if content else None,
                }
                if tool_calls:
                    assistant_msg["tool_calls"] = tool_calls
                out.append(assistant_msg)
            elif role == "tool":
                # Internal message format uses ``tool_use_id`` (matching
                # Anthropic's shape — see build_tool_result_message). Read
                # that key here, not ``tool_call_id``, otherwise the
                # outgoing request carries ``tool_call_id=""`` and strict
                # providers (DeepSeek, etc.) reject it with
                # "Messages with role 'tool' must be a response to a
                # preceding message with 'tool_calls'".
                tool_call_id = m.get("tool_use_id", "")
                out.append({
                    "role": "tool",
                    "tool_call_id": tool_call_id,
                    "content": content,
                })
        return out

    @staticmethod
    def build_tool_list(tool_specs):
        """Convert our Anthropic-shaped tool specs to OpenAI function-calling format.

        Each input_schema dict becomes a JSON Schema ``parameters`` object,
        passed through as-is. Some providers (LM Studio) require
        ``parameters.properties`` to always be a present object, even empty;
        dropping it for no-arg tools causes an HTTP 400. Always keeping
        ``properties`` (defaulting to ``{}``) is valid JSON Schema and matches
        OpenAI's own no-arg tool examples, so it is the safer default.
        """
        tools = []
        for spec in tool_specs:
            schema = spec.get("input_schema") or {"type": "object", "properties": {}}
            tools.append({
                "type": "function",
                "function": {
                    "name": spec["name"],
                    "description": spec["description"],
                    "parameters": schema,
                },
            })
        return tools

    @staticmethod
    def build_tool_result_message(tool_use_id, content):
        """Return a message dict for sending a tool result back to the model.

        The internal message format uses ``tool_use_id`` (matching
        Anthropic's shape — see ``_build_messages``). Keeping one key
        name across writers and readers means a tool result round-trips
        intact; if the writer used ``tool_call_id`` and the reader used
        ``tool_use_id`` the outgoing request would carry an empty id and
        strict providers (DeepSeek, etc.) would reject it with
        "Messages with role 'tool' must be a response to a preceding
        message with 'tool_calls'".
        """
        return {
            "role": "tool",
            "tool_use_id": tool_use_id,
            "content": content if isinstance(content, str) else json.dumps(content, default=str),
        }


class _CancelledResponse:
    status = 200

    @staticmethod
    def readline():
        return b""

    @staticmethod
    def close():
        return None
