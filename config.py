"""Persistent configuration for AgenticGIS, backed by ``QSettings``.

All settings live under the ``AgenticGIS/`` group so they survive QGIS
restarts and are scoped to the plugin.
"""

from qgis.PyQt.QtCore import QSettings

_GROUP = "AgenticGIS"

# Connection modes the user can pick in the Settings dialog.
MODE_CLI_TOOL = "cli_tool"          # use an installed, already-logged-in agent CLI
MODE_API_KEY = "api_key"            # talk to the provider API directly  # pragma: allowlist secret
MODE_CUSTOM = "custom"              # any OpenAI-compatible or Anthropic-compatible endpoint
MODE_SUBSCRIPTION = "subscription"  # legacy alias for older CLI-agent settings

DEFAULTS = {
    "connection_mode": MODE_API_KEY,
    # CLI-tool mode
    "cli_tool": "claude",
    "cli_path": "",                # explicit binary path; empty => auto-detect on PATH
    "cli_args": "",                # optional extra CLI flags for advanced users
    "cli_model": "",               # model to pass to the CLI agent (--model)
    # API-key mode
    "provider": "anthropic",
    "model": "claude-opus-4-8",
    "api_key": "",
    "api_base_url": "",          # override built-in provider base URL in API-key mode
    # What the Settings "API key" tab holds while another mode is active ("provider" and
    # "model" then describe that mode). Empty in settings saved by 0.4.6 and older.
    "api_provider": "",
    "api_model": "",
    # Custom endpoint (when provider == "custom")
    "custom_base_url": "",
    "custom_api_key": "",       # separate from api_key (API-key mode)
    "custom_format": "openai",
    "custom_model": "",
    # Behaviour
    "system_prompt": "",           # empty => built-in default
    "auto_run": True,              # execute generated PyQGIS without confirmation
    "max_iterations": 25,          # hard cap on agent tool-use iterations (0 or less => unlimited)
    # When True, run_pyqgis refuses (returns an error) if agent code calls a
    # "dangerous" builtin — os.system, subprocess, shutil.rmtree, ctypes, etc.
    # Users can opt out per-call by setting ``ALLOW_DANGEROUS = True`` at the
    # top of their code.
    "confirm_dangerous_calls": True,
    # User can choose "Always allow" in the external access permission popup.
    # This permits future file/path/URL/database access without prompting.
    "external_access_always_allowed": False,
    # Local MCP bridge: exposes the QGIS tools to external agent CLIs
    # (Claude Code, Codex, OpenCode, …) over localhost. See README
    # "External agent access (MCP)".
    "mcp_enabled": True,
    "mcp_host": "127.0.0.1",
    "mcp_port": 7317,              # fixed default so client configs stay valid; 0 => random port
    # Performance
    "main_thread_timeout": 60.0,      # seconds for main-thread operations
    "processing_timeout": 0.0,        # 0 or less => unlimited processing task setup wait
    "mcp_poll_interval": 0.5,         # seconds for MCP server poll interval
    # Latency: use a cheaper/faster model for hidden context-compaction summaries.
    # Empty string (default) means "same model as the chat model".
    "compaction_model": "",
    # UI: multiplier for every font size in the chat dock and settings dialog.
    "font_scale": 1.0,
}


class Config:
    """Thin typed wrapper around ``QSettings`` for plugin options."""

    def __init__(self):
        self._s = QSettings()

    def _key(self, name):
        return f"{_GROUP}/{name}"

    def get(self, name, default=None):
        if default is None:
            default = DEFAULTS.get(name)
        value = self._s.value(self._key(name), default)
        # QSettings stores everything as strings on some platforms; coerce
        # back to the type of the default so callers get real bools/ints.
        if isinstance(default, bool):
            if isinstance(value, str):
                return value.lower() in ("true", "1", "yes")
            return bool(value)
        if isinstance(default, int) and not isinstance(default, bool):
            try:
                return int(value)
            except (TypeError, ValueError):
                return default
        if isinstance(default, float):
            try:
                return float(value)
            except (TypeError, ValueError):
                return default
        return value

    def set(self, name, value):
        self._s.setValue(self._key(name), value)

    def all(self):
        return {name: self.get(name) for name in DEFAULTS}
