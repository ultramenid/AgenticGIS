"""Use an installed, already-logged-in agent CLI as a model proxy.

This backend no longer exposes QGIS through MCP to the spawned CLI. Instead it
prompts the CLI for a small JSON instruction, then AgenticGIS executes any QGIS
tool calls in-process just like the custom/API backends. Because the CLI is
already authenticated, no API key is needed and AgenticGIS never reads the
CLI-owned OAuth tokens.

Conversation continuity is handled per-tool: Claude Code returns a
``session_id`` we ``--resume`` on later turns.

Reliability hardening
---------------------
* Robust JSONL parsing — read raw bytes and split on ``\\n`` ourselves, so
  multi-line JSON records (or two records in one ``write()``) survive.
* Background pipe readers so a verbose CLI cannot deadlock us by
  filling the 64 kB pipe buffer. One daemon thread per pipe does the
  blocking reads; parsing and event emission stay on the caller's
  thread. (``select`` is not usable here: on Windows it accepts only
  sockets, never pipes.)
* ``start_new_session=True`` so Ctrl-C in the spawned CLI doesn't kill
  QGIS, and so child file descriptors don't leak.
* A bounded ``kill_timeout`` (5 s) before we escalate to ``SIGKILL`` if
  the process refuses to terminate cleanly.
"""

import json
import os
import platform
import queue
import shlex
import shutil
import signal
import subprocess  # nosec B404
import tempfile
import threading
import time

from .feedback import BackendFeedback, QT_TRANSLATE_NOOP
from ..core import tools as tools_mod
from ..core.dev_logging import log_event
from .adapters import (
    AntigravityAdapter,
    ClaudeAdapter,
    CodexAdapter,
    CopilotAdapter,
    CursorAdapter,
    DefaultAdapter,
    DevinAdapter,
    GeminiAdapter,
    KimiAdapter,
    KiroAdapter,
    OpenCodeAdapter,
    PiAdapter,
    QwenAdapter,
    get_adapter,
    normalize_tool_name,
)
from .base import (
    AgentBackend,
    AgentEvent,
    EventType,
    _dispatch_one_tool,
    agent_iteration_steps,
    emit_result_visuals,
)
from .openai_backend import build_system_prompt as _build_system_prompt

CLI_AGENT_CATALOG = (
    {
        "id": "claude",
        "label": "Claude Code",
        "commands": ("claude",),
        "credential_style": BackendFeedback(
            QT_TRANSLATE_NOOP("BackendFeedback", "Claude subscription or Anthropic credentials")
        ),
        "warning": BackendFeedback(
            QT_TRANSLATE_NOOP("BackendFeedback", "Provider policy may treat third-party automation differently.")
        ),
        "adapter_class": ClaudeAdapter,
    },
    {
        "id": "codex",
        "label": "Codex CLI",
        "commands": ("codex",),
        "credential_style": BackendFeedback(
            QT_TRANSLATE_NOOP("BackendFeedback", "OpenAI API key or ChatGPT account in Codex")
        ),
        "adapter_class": CodexAdapter,
    },
    {
        "id": "cursor",
        "label": "Cursor Agent",
        "commands": ("cursor-agent", "cursor"),
        "credential_style": BackendFeedback(
            QT_TRANSLATE_NOOP("BackendFeedback", "Cursor account or configured provider keys")
        ),
        "adapter_class": CursorAdapter,
    },
    {
        "id": "gemini",
        "label": "Gemini CLI",
        "commands": ("gemini",),
        "credential_style": BackendFeedback(QT_TRANSLATE_NOOP("BackendFeedback", "Google account or Gemini API key")),
        "adapter_class": GeminiAdapter,
    },
    {
        "id": "antigravity",
        "label": "Antigravity CLI",
        "commands": ("agy", "antigravity"),
        "credential_style": BackendFeedback(
            QT_TRANSLATE_NOOP("BackendFeedback", "Google account or Antigravity credentials")
        ),
        "adapter_class": AntigravityAdapter,
    },
    {
        "id": "copilot",
        "label": "GitHub Copilot CLI",
        "commands": ("gh", "copilot"),
        "credential_style": BackendFeedback(QT_TRANSLATE_NOOP("BackendFeedback", "GitHub Copilot subscription")),
        "adapter_class": CopilotAdapter,
    },
    {
        "id": "opencode",
        "label": "OpenCode",
        "commands": ("opencode",),
        "credential_style": BackendFeedback(QT_TRANSLATE_NOOP("BackendFeedback", "Provider keys in OpenCode config")),
        "adapter_class": OpenCodeAdapter,
    },
    {
        "id": "qwen",
        "label": "Qwen Code",
        "commands": ("qwen",),
        "credential_style": BackendFeedback(QT_TRANSLATE_NOOP("BackendFeedback", "DashScope or Qwen API key")),
        "adapter_class": QwenAdapter,
    },
    {
        "id": "grok",
        "label": "Grok",
        "commands": ("grok",),
        "credential_style": BackendFeedback(QT_TRANSLATE_NOOP("BackendFeedback", "xAI account or key")),
        "adapter_class": DefaultAdapter,
    },
    {
        "id": "hermes",
        "label": "Hermes",
        "commands": ("hermes",),
        "credential_style": BackendFeedback(QT_TRANSLATE_NOOP("BackendFeedback", "Configured provider keys")),
        "adapter_class": DefaultAdapter,
    },
    {
        "id": "kimi",
        "label": "Kimi CLI",
        "commands": ("kimi",),
        "credential_style": BackendFeedback(QT_TRANSLATE_NOOP("BackendFeedback", "Moonshot/Kimi API key")),
        "adapter_class": KimiAdapter,
    },
    {
        "id": "devin",
        "label": "Devin for Terminal",
        "commands": ("devin",),
        "credential_style": BackendFeedback(QT_TRANSLATE_NOOP("BackendFeedback", "Devin account")),
        "adapter_class": DevinAdapter,
    },
    {
        "id": "deepseek_tui",
        "label": "DeepSeek TUI",
        "commands": ("deepseek", "deepseek-tui"),
        "credential_style": BackendFeedback(QT_TRANSLATE_NOOP("BackendFeedback", "DeepSeek API key")),
        "adapter_class": DefaultAdapter,
    },
    {
        "id": "pi",
        "label": "Pi",
        "commands": ("pi",),
        "credential_style": BackendFeedback(QT_TRANSLATE_NOOP("BackendFeedback", "Pi account")),
        "adapter_class": PiAdapter,
    },
    {
        "id": "mistral_vibe",
        "label": "Mistral Vibe CLI",
        "commands": ("mistral-vibe", "vibe"),
        "credential_style": BackendFeedback(QT_TRANSLATE_NOOP("BackendFeedback", "Mistral API key")),
        "adapter_class": DefaultAdapter,
    },
    {
        "id": "kiro",
        "label": "Kiro CLI",
        "commands": ("kiro",),
        "credential_style": BackendFeedback(QT_TRANSLATE_NOOP("BackendFeedback", "AWS credentials")),
        "adapter_class": KiroAdapter,
    },
    {
        "id": "kilo",
        "label": "Kilo",
        "commands": ("kilo",),
        "credential_style": BackendFeedback(QT_TRANSLATE_NOOP("BackendFeedback", "Configured provider keys")),
        "adapter_class": DefaultAdapter,
    },
    {
        "id": "qoder",
        "label": "Qoder CLI",
        "commands": ("qoder",),
        "credential_style": BackendFeedback(QT_TRANSLATE_NOOP("BackendFeedback", "Qoder account or provider keys")),
        "adapter_class": DefaultAdapter,
    },
)

_AGENT_BY_ID = {agent["id"]: agent for agent in CLI_AGENT_CATALOG}
_BINARY_RESOLUTION_CACHE = {}
_BINARY_RESOLUTION_LOCK = threading.Lock()
_BINARY_MISS_TTL_SECONDS = 300.0


def agent_by_id(agent_id):
    """Return a CLI agent catalog entry by id, or None."""
    return _AGENT_BY_ID.get(agent_id)


def _windows_pathexts():
    raw = os.environ.get("PATHEXT") or ".EXE;.CMD;.BAT;.COM"
    exts = []
    for ext in raw.split(";"):
        value = ext.strip().lower()
        if not value:
            continue
        if not value.startswith("."):
            value = "." + value
        if value not in exts:
            exts.append(value)
    for ext in (".exe", ".cmd", ".bat", ".com"):
        if ext not in exts:
            exts.append(ext)
    return tuple(exts)


def _expand_candidate_path(path):
    expanded = os.path.expandvars(str(path))
    if platform.system() == "Windows":
        home = _windows_home_dir()
        if home and expanded == "~":
            return home
        if home and expanded.startswith(("~/", "~\\")):
            return os.path.join(home, expanded[2:].lstrip("\\/"))
    return os.path.expanduser(expanded)


def _is_usable_file(path):
    if not path:
        return False
    path = _expand_candidate_path(path)
    if not os.path.isfile(path):
        return False
    if platform.system() == "Windows":
        return os.path.splitext(path)[1].lower() in _windows_pathexts()
    return os.access(path, os.X_OK)


def _subprocess_cmd(cmd):
    """Wrap .cmd/.bat files with ``cmd.exe /c`` on Windows.

    On Windows only .exe files are directly executable by the OS loader.
    npm-global and Scoop shims are .cmd files; without this wrapper
    subprocess raises WinError 193 / WinError 2.
    """
    if not cmd or platform.system() != "Windows":
        return list(cmd)
    binary = cmd[0]
    if isinstance(binary, str) and binary.lower().endswith((".cmd", ".bat")):
        return ["cmd.exe", "/c"] + list(cmd)
    return list(cmd)


_WINDOWS_CMDLINE_LIMIT = 30000


def _cmdline_too_long(cmd):
    """True when ``cmd`` would exceed Windows' CreateProcess command line.

    CreateProcess caps the whole command line at 32767 chars and fails with
    WinError 206 ("The filename or extension is too long") past that. The
    AgenticGIS system prompt plus tool specs is already ~30K, so any adapter
    that passes the prompt on argv overflows. Margin left for quoting.
    """
    if platform.system() != "Windows":
        return False
    return sum(len(str(part)) + 3 for part in cmd) > _WINDOWS_CMDLINE_LIMIT


def _creation_flags():
    """Return ``creationflags`` that suppress the console window on Windows.

    Without ``CREATE_NO_WINDOW`` (Win32 0x08000000), Windows briefly
    allocates a console for every spawned CLI binary (codex.exe,
    gemini.cmd, gh.exe, ...) and shows it as a flashing terminal popup,
    even when ``stdout``/``stderr`` are captured. Returning 0 on
    non-Windows keeps the default behaviour (which on POSIX does not
    open a visible window).

    The constant is referenced as ``subprocess.CREATE_NO_WINDOW`` on
    Python 3.7+; the literal is used here as a fallback for type-checkers
    that don't see the attribute.
    """
    if platform.system() == "Windows":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return 0


def _start_pipe_readers(streams):
    """Pump each pipe on its own daemon thread; return ``(queue, threads)``.

    ``select`` accepts only sockets on Windows, so a select-driven pipe loop
    raises OSError there and abandons the child's output -- the CLI agent runs
    and exits but nothing is ever read, surfacing as "completed without
    returning a response". A blocking ``read`` per pipe in its own thread is
    portable.

    Items are ``(stream, chunk)``; ``(stream, None)`` marks EOF. Callers drain
    the queue on their own thread, so parsing and event emission stay off
    these threads.
    """
    chunks = queue.Queue()

    def pump(stream):
        try:
            while True:
                # bufsize=0 makes this one read syscall, returning whatever is
                # available, so streaming output still arrives incrementally.
                chunk = stream.read(4096)
                if not chunk:
                    break
                chunks.put((stream, chunk))
        except (OSError, ValueError):  # nosec B110 - pipe closed on shutdown
            pass
        finally:
            chunks.put((stream, None))

    threads = []
    for stream in streams:
        if stream is None:
            continue
        thread = threading.Thread(target=pump, args=(stream,), daemon=True)
        thread.start()
        threads.append(thread)
    return chunks, threads


def _decode_process_output(data):
    if not data:
        return ""
    if isinstance(data, str):
        return data
    return data.decode("utf-8", errors="replace")


def _process_output(result):
    stdout = _decode_process_output(getattr(result, "stdout", b""))
    stderr = _decode_process_output(getattr(result, "stderr", b""))
    return f"{stdout}\n{stderr}".strip()


def _looks_like_agent_binary(path):
    """Filter out launcher stubs that exist but immediately report missing tools."""
    try:
        result = subprocess.run(  # nosec B603
            _subprocess_cmd([path, "--version"]),
            capture_output=True,
            timeout=4,
            creationflags=_creation_flags(),
        )
    except Exception:
        return True
    output = _process_output(result).lower()
    if result.returncode == 127 and "not found in path" in output:
        return False
    return True


def _unique_paths(paths):
    seen = set()
    for path in paths:
        if not path:
            continue
        expanded = _expand_candidate_path(path)
        key = os.path.normcase(os.path.abspath(expanded))
        if key in seen:
            continue
        seen.add(key)
        yield expanded


def _windows_home_dir():
    userprofile = os.environ.get("USERPROFILE") or ""
    if userprofile:
        return userprofile
    home_drive = os.environ.get("HOMEDRIVE") or ""
    home_path = os.environ.get("HOMEPATH") or ""
    if home_drive and home_path:
        return home_drive + home_path
    expanded = os.path.expanduser("~")
    if expanded and expanded != "~":
        return expanded
    return ""


def _empty_runtime_dir(name):
    path = os.path.join(tempfile.gettempdir(), "AgenticGIS", name)
    os.makedirs(path, exist_ok=True)
    return path


_COMMON_RUNTIME_ENV = {
    "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
    "OPENCODE_DISABLE_CLAUDE_CODE": "1",
    "OPENCODE_DISABLE_CLAUDE_CODE_PROMPT": "1",
    "OPENCODE_DISABLE_CLAUDE_CODE_SKILLS": "1",
    "OPENCODE_DISABLE_LSP_DOWNLOAD": "1",
    "OPENCODE_DISABLE_MODELS_FETCH": "1",
    "PI_OFFLINE": "1",
}


_RUNTIME_PATH_HINTS = (
    # Tool-specific well-known bin dirs
    "~/.local/bin",
    "~/.opencode/bin",
    "~/.codex/bin",
    "~/.gemini/bin",
    "~/.claude/local",
    "~/.kimi-code/bin",
    "~/.kiro/bin",
    "~/node_modules/.bin",
    # System package managers
    "/opt/homebrew/bin",
    "/opt/homebrew/Cellar/node/*/bin",
    "/opt/local/bin",  # MacPorts
    "/usr/local/bin",
    "/usr/bin",
    "/bin",
    "/snap/bin",
)


_ENV_AUTH_KEYS = {
    "pi": (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_OAUTH_TOKEN",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "DEEPSEEK_API_KEY",
        "XAI_API_KEY",
        "OPENROUTER_API_KEY",
        "KIMI_API_KEY",
        "MISTRAL_API_KEY",
    ),
}


_EXTRA_CANDIDATE_ROOTS = {
    "claude": ("~/.claude/local", "~/.local/share/claude"),
    "opencode": ("~/.opencode/bin",),
    "gemini": ("~/.gemini/bin",),
    "codex": ("~/.codex/bin",),
    "kimi": ("~/.kimi-code/bin", "~/.kimi/bin"),
    "kiro": ("~/.kiro/bin",),
    "pi": (
        "~/.pi/bin",
        "~/.local/share/pi",
        "/opt/homebrew/bin",
        "/opt/homebrew/Cellar/node/*/bin",
    ),
    "antigravity": (
        "~/.gemini/antigravity/bin",
        "~/.gemini/bin",
        "~/Library/Application Support/Antigravity/bin",
        "/Applications/Antigravity.app/Contents/Resources/bin",
        "~/.antigravity/bin",
    ),
}


def _existing_dirs(paths):
    out = []
    for path in paths:
        if not path:
            continue
        expanded = _expand_candidate_path(path)
        if "*" in expanded:
            import glob

            candidates = glob.glob(expanded)
        else:
            candidates = [expanded]
        for candidate in candidates:
            if os.path.isdir(candidate):
                out.append(candidate)
    return out


def _prepend_path(env, paths):
    path_key = next((key for key in env if key.lower() == "path"), "PATH")
    existing = env.get(path_key, "")
    seen = set()
    merged = []
    for entry in list(paths) + [part for part in existing.split(os.pathsep) if part]:
        norm = os.path.normcase(os.path.abspath(_expand_candidate_path(entry)))
        if norm in seen:
            continue
        seen.add(norm)
        merged.append(entry)
    env[path_key] = os.pathsep.join(merged)


def _scrub_child_env(env):
    exact = {
        "CODEX_CI",
        "CODEX_SANDBOX",
        "CODEX_SANDBOX_NETWORK_DISABLED",
        "CODEX_THREAD_ID",
        "CLAUDE_CODE_SSE_PORT",
        "CLAUDE_CODE_ENTRYPOINT",
        "PYTHONHOME",
        "PYTHONPATH",
    }
    prefixes = (
        "MCP__PLUGIN_",
        "SUPERPOWERS_",
    )
    for key in list(env):
        upper = key.upper()
        if upper in exact or any(upper.startswith(prefix) for prefix in prefixes):
            env.pop(key, None)


def _windows_program_dirs():
    yielded = False
    for key in (
        "LOCALAPPDATA",
        "APPDATA",
        "ProgramFiles",
        "ProgramFiles(x86)",
        "ProgramData",
    ):
        value = os.environ.get(key)
        if value:
            yielded = True
            yield value
    userprofile = _windows_home_dir()
    if userprofile:
        yielded = True
        yield os.path.join(userprofile, ".local", "bin")
        yield os.path.join(userprofile, "AppData", "Roaming")
        yield os.path.join(userprofile, "AppData", "Local")
    if not yielded:
        yield "~/.local/bin"
        yield "~/AppData/Roaming/npm"
        yield "~/AppData/Local/Programs"


def _windows_registry_path_dirs():
    """Yield PATH entries from the Windows registry.

    QGIS on Windows launches through OSGeo4W batch files that rebuild PATH
    from scratch, so the user's own PATH entries -- where npm, Scoop, Volta
    and winget shims live -- are frequently absent from ``os.environ`` even
    though a terminal would find the binary instantly. The registry holds the
    durable value, so read it directly.
    """
    try:
        import winreg
    except Exception:
        return
    for root, subkey in (
        (winreg.HKEY_CURRENT_USER, "Environment"),
        (
            winreg.HKEY_LOCAL_MACHINE,
            "SYSTEM\\CurrentControlSet\\Control\\Session Manager\\Environment",
        ),
    ):
        try:
            with winreg.OpenKey(root, subkey) as key:
                value, _kind = winreg.QueryValueEx(key, "Path")
        except Exception:  # nosec B112 - missing/denied key is normal
            continue
        for entry in str(value).split(os.pathsep):
            entry = entry.strip().strip('"')
            if entry:
                yield os.path.expandvars(entry)


def _windows_package_manager_bin_dirs():
    """Yield known package-manager binary/shim directories on Windows.

    These are directories where executables land directly (no further
    sub-path joining needed).  Checked in order: env-var-customised paths
    first, then well-known defaults.
    """
    userprofile = _windows_home_dir()
    localappdata = os.environ.get("LOCALAPPDATA") or (
        os.path.join(userprofile, "AppData", "Local") if userprofile else ""
    )
    appdata = os.environ.get("APPDATA") or (
        os.path.join(userprofile, "AppData", "Roaming") if userprofile else ""
    )
    programfiles = os.environ.get("ProgramFiles") or ""
    programdata = os.environ.get("ProgramData") or ""

    npm_prefix = (
        os.environ.get("NPM_CONFIG_PREFIX") or os.environ.get("npm_config_prefix") or ""
    )
    if npm_prefix:
        # Windows npm global shims live directly in the prefix. Some custom
        # prefixes still use a bin subdir, so check both.
        yield npm_prefix
        yield os.path.join(npm_prefix, "bin")

    # npm global: on Windows executables land directly in the prefix dir.
    # Default prefix is %APPDATA%\npm (NOT %APPDATA%\npm\bin as on Unix).
    if appdata:
        yield os.path.join(appdata, "npm")

    if userprofile:
        # User-level toolchain bins that GUI apps commonly miss when PATH is
        # stripped. Mirrors Open Design's "well known user toolchain bins"
        # approach, adjusted for Windows npm shim layout.
        for path in (
            os.path.join(userprofile, ".local", "bin"),
            os.path.join(userprofile, ".codex", "bin"),
            os.path.join(userprofile, ".vite-plus", "bin"),
            os.path.join(userprofile, ".bun", "bin"),
            os.path.join(userprofile, ".cargo", "bin"),
            os.path.join(userprofile, ".asdf", "shims"),
            os.path.join(userprofile, "node_modules", ".bin"),
            os.path.join(userprofile, ".npm-global"),
            os.path.join(userprofile, ".npm-global", "bin"),
            os.path.join(userprofile, ".npm-packages"),
            os.path.join(userprofile, ".npm-packages", "bin"),
            os.path.join(userprofile, ".local", "share", "mise", "shims"),
            os.path.join(
                userprofile,
                ".local",
                "share",
                "mise",
                "installs",
                "npm-openai-codex",
                "*",
                "bin",
            ),
            os.path.join(
                userprofile, ".local", "share", "mise", "installs", "node", "*", "bin"
            ),
            os.path.join(userprofile, ".nvm", "versions", "node", "*", "bin"),
            os.path.join(
                userprofile,
                ".local",
                "share",
                "fnm",
                "node-versions",
                "*",
                "installation",
                "bin",
            ),
            os.path.join(
                userprofile, ".fnm", "node-versions", "*", "installation", "bin"
            ),
        ):
            yield path

    bun_install = os.environ.get("BUN_INSTALL") or ""
    if bun_install:
        yield os.path.join(bun_install, "bin")

    # Scoop shims (per-user install)
    scoop_root = os.environ.get("SCOOP") or (
        os.path.join(userprofile, "scoop") if userprofile else ""
    )
    if scoop_root:
        yield os.path.join(scoop_root, "shims")

    # Scoop shims (system-wide install)
    scoop_global = os.environ.get("SCOOP_GLOBAL") or (
        os.path.join(programdata, "scoop") if programdata else ""
    )
    if scoop_global:
        yield os.path.join(scoop_global, "shims")

    # Volta shims: %VOLTA_HOME%\bin or %LOCALAPPDATA%\Volta\bin
    volta_home = os.environ.get("VOLTA_HOME") or (
        os.path.join(localappdata, "Volta") if localappdata else ""
    )
    if volta_home:
        yield os.path.join(volta_home, "bin")
    # Volta system installer puts binaries directly in %ProgramFiles%\Volta
    if programfiles:
        yield os.path.join(programfiles, "Volta")

    # Chocolatey: %ChocolateyInstall%\bin
    choco = os.environ.get("ChocolateyInstall") or (
        os.path.join(programdata, "chocolatey") if programdata else ""
    )
    if choco:
        yield os.path.join(choco, "bin")

    # pnpm global: %PNPM_HOME% or %LOCALAPPDATA%\pnpm
    pnpm_home = os.environ.get("PNPM_HOME") or (
        os.path.join(localappdata, "pnpm") if localappdata else ""
    )
    if pnpm_home:
        yield pnpm_home

    # nvm-windows: NVM_SYMLINK points to the currently active Node.js dir
    nvm_symlink = os.environ.get("NVM_SYMLINK")
    if nvm_symlink:
        yield nvm_symlink
    # NVM_HOME contains per-version subdirs; the active symlink is better but
    # fall back to probing version dirs via glob in _candidate_paths.
    nvm_home = os.environ.get("NVM_HOME")
    if nvm_home:
        yield nvm_home

    # Yarn global: %LOCALAPPDATA%\Yarn\bin
    if localappdata:
        yield os.path.join(localappdata, "Yarn", "bin")

    # winget managed symlinks: %LOCALAPPDATA%\Microsoft\WinGet\Links
    if localappdata:
        yield os.path.join(localappdata, "Microsoft", "WinGet", "Links")

    # Windows Store/App Installer aliases, including Codex app aliases, are
    # normally on a terminal PATH but often absent from GUI-launched QGIS.
    if localappdata:
        yield os.path.join(localappdata, "Microsoft", "WindowsApps")

    # Microsoft Store package payloads can expose Codex under WindowsApps.
    # Best-effort glob; if Windows denies listing this folder it is ignored.
    if programfiles:
        yield os.path.join(programfiles, "WindowsApps", "OpenAI.Codex_*", "app")

    # Durable user/system PATH from the registry -- last so explicit
    # well-known dirs above still win, but nothing on the real PATH is lost.
    for path in _windows_registry_path_dirs():
        yield path


def _unix_package_manager_bin_dirs():
    """Yield known package-manager binary directories on macOS and Linux.

    Called when QGIS launches without the user's full shell PATH.
    Respects env-var overrides before falling back to well-known defaults.
    Glob patterns (``*``) are left in place — callers that pass results
    through ``_existing_dirs`` or ``_resolve_binary`` expand them correctly.
    """
    # Volta: $VOLTA_HOME/bin or ~/.volta/bin
    volta_home = os.environ.get("VOLTA_HOME") or "~/.volta"
    yield os.path.join(volta_home, "bin")

    # nvm: newest installed Node version first when glob-sorted
    nvm_dir = os.environ.get("NVM_DIR") or "~/.nvm"
    yield os.path.join(nvm_dir, "versions", "node", "*", "bin")

    # fnm (Fast Node Manager): env var or OS-specific defaults
    fnm_dir = os.environ.get("FNM_DIR")
    if fnm_dir:
        yield os.path.join(fnm_dir, "node-versions", "*", "installation", "bin")
    else:
        yield "~/.local/share/fnm/node-versions/*/installation/bin"
        yield "~/Library/Application Support/fnm/node-versions/*/installation/bin"

    # asdf version manager shims: $ASDF_DATA_DIR/shims or ~/.asdf/shims
    asdf_data = os.environ.get("ASDF_DATA_DIR") or "~/.asdf"
    yield os.path.join(asdf_data, "shims")

    # mise / rtx shims: $MISE_DATA_DIR/shims or ~/.local/share/mise/shims
    mise_data = os.environ.get("MISE_DATA_DIR") or "~/.local/share/mise"
    yield os.path.join(mise_data, "shims")
    yield "~/.mise/shims"

    # pnpm global bin: $PNPM_HOME or ~/.local/share/pnpm
    pnpm_home = os.environ.get("PNPM_HOME") or "~/.local/share/pnpm"
    yield pnpm_home

    # Yarn global bin: $YARN_GLOBAL_FOLDER/bin or ~/.yarn/bin
    yarn_global = os.environ.get("YARN_GLOBAL_FOLDER")
    yield os.path.join(yarn_global, "bin") if yarn_global else "~/.yarn/bin"

    # MacPorts
    yield "/opt/local/bin"


def _command_file_names(command, system=None):
    system = system or platform.system()
    if system == "Windows":
        if os.path.splitext(command)[1].lower() in _windows_pathexts():
            return (command,)
        return tuple(f"{command}{ext}" for ext in _windows_pathexts()) + (command,)
    return (command,)


def _agent_id_for_binary_path(path, system=None):
    """Infer the catalog agent from a selected binary path, if possible."""
    if not path:
        return None
    system = system or platform.system()
    base = os.path.basename(str(path).replace("\\", "/")).lower()
    stem, _ext = os.path.splitext(base)
    for agent in CLI_AGENT_CATALOG:
        for command in agent.get("commands", (agent["id"],)):
            names = {name.lower() for name in _command_file_names(command, system)}
            stems = {os.path.splitext(name)[0] for name in names}
            if base in names or stem in stems:
                return agent["id"]
    return None


def _candidate_paths(tool, command, system=None):
    """Known install locations when QGIS launches without the user's shell PATH."""
    system = system or platform.system()
    names = _command_file_names(command, system)
    paths = []

    if system == "Windows":
        # 1. Package-manager shim/bin dirs — executables live here directly.
        for bin_dir in _windows_package_manager_bin_dirs():
            for name in names:
                paths.append(os.path.join(bin_dir, name))

        # 2. nvm-windows version dirs via glob (%NVM_HOME%\v*\)
        nvm_home = os.environ.get("NVM_HOME")
        if nvm_home:
            import glob as _glob

            for ver_dir in sorted(
                _glob.glob(os.path.join(nvm_home, "v*")), reverse=True
            ):
                for name in names:
                    paths.append(os.path.join(ver_dir, name))

        # 3. Broader program-root dirs with common sub-path patterns.
        for root in _windows_program_dirs():
            for name in names:
                paths.extend(
                    [
                        os.path.join(root, name),
                        os.path.join(root, "npm", name),
                        os.path.join(root, "bin", name),
                        os.path.join(root, "Programs", name),
                        os.path.join(root, "Programs", tool, name),
                        os.path.join(root, tool, name),
                        os.path.join(root, "Claude", name),
                        os.path.join(root, "ClaudeCode", name),
                        os.path.join(root, "Anthropic", "Claude Code", name),
                    ]
                )

        # 4. Per-tool known install roots, e.g. ~/.codex/bin/codex.cmd.
        for root in _EXTRA_CANDIDATE_ROOTS.get(tool, ()):
            for name in names:
                paths.append(os.path.join(root, name))
        return list(_unique_paths(paths))

    # 1. Package-manager shim/bin dirs (Volta, nvm, fnm, asdf, mise, pnpm, Yarn…)
    for bin_dir in _unix_package_manager_bin_dirs():
        for name in names:
            paths.append(os.path.join(bin_dir, name))

    # 2. Common user-local and npm-global dirs
    home_roots = [
        "~/.local/bin",
        f"~/.{tool}/bin",
        f"~/.{tool}/local",
        "~/.npm-global/bin",
        "~/node_modules/.bin",
    ]

    # 3. System-wide package manager prefixes
    package_roots = [
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/snap/bin",
        "/opt/local/bin",  # MacPorts
    ]
    if system == "Darwin":
        package_roots.extend(
            [
                "/opt/homebrew/Cellar/node/*/bin",
                "/Applications/Claude.app/Contents/MacOS",
                "/Applications/Claude Code.app/Contents/MacOS",
            ]
        )

    for root in home_roots + package_roots:
        for name in names:
            paths.append(os.path.join(root, name))

    # 4. Per-tool known install roots
    for root in _EXTRA_CANDIDATE_ROOTS.get(tool, ()):
        for name in names:
            paths.append(os.path.join(root, name))

    return list(_unique_paths(paths))


def _binary_resolution_key(tool, explicit_path):
    path = ""
    if explicit_path:
        expanded = _expand_candidate_path(explicit_path)
        path = os.path.normcase(os.path.abspath(expanded))
    return str(tool or ""), path


def _resolve_binary_uncached(tool, explicit_path):
    if explicit_path and _is_usable_file(explicit_path):
        return explicit_path
    agent = agent_by_id(tool)
    command_names = agent.get("commands", (tool,)) if agent else (tool,)
    for command in command_names:
        found = shutil.which(command)
        if found and _looks_like_agent_binary(found):
            return found
        for candidate in _candidate_paths(tool, command):
            if "*" in candidate:
                import glob

                expanded = sorted(glob.glob(candidate), reverse=True)
            else:
                expanded = [candidate]
            for path in expanded:
                if _is_usable_file(path) and _looks_like_agent_binary(path):
                    return path
    return None


def _resolve_binary(tool, explicit_path):
    key = _binary_resolution_key(tool, explicit_path)
    now = time.monotonic()
    with _BINARY_RESOLUTION_LOCK:
        cached = _BINARY_RESOLUTION_CACHE.get(key)
        if cached is not None:
            path, cached_at = cached
            if path:
                if _is_usable_file(path):
                    return path
                _BINARY_RESOLUTION_CACHE.pop(key, None)
            elif now - cached_at < _BINARY_MISS_TTL_SECONDS:
                return None

        path = _resolve_binary_uncached(tool, explicit_path)
        _BINARY_RESOLUTION_CACHE[key] = (path, now)
        return path


def scan_cli_agents(path_overrides=None):
    """Return catalog rows with detected path/install status."""
    path_overrides = path_overrides or {}
    rows = []
    for index, agent in enumerate(CLI_AGENT_CATALOG):
        row = dict(agent)
        path = _resolve_binary(agent["id"], path_overrides.get(agent["id"], ""))
        row["path"] = path or ""
        row["real_path"] = os.path.realpath(path) if path else ""
        row["installed"] = bool(path)
        row["_catalog_index"] = index
        rows.append(row)
    rows.sort(key=lambda row: (not row["installed"], row["_catalog_index"]))
    return rows


_MALFORMED_CALL_MARKERS = ("malformed function call", "improperly formatted function call")


def _hold_malformed_call_errors(emit, held):
    """Wrap ``emit`` so Gemini's malformed-tool-call errors land in ``held`` instead of the UI."""
    def wrapped(event):
        if event.type == EventType.ERROR:
            text = str((event.data or {}).get("error", "")).lower()
            if any(marker in text for marker in _MALFORMED_CALL_MARKERS):
                held.append(event)
                return
        emit(event)
    return wrapped


class NormalizingStream:
    """Reads raw JSONL lines from a CLI subprocess and emits AgentEvents.

    The single bridge between a CLI's wire format and the AgentEvent
    emit pipeline. ``send()`` reads ``final_text`` and
    ``pending_tool_call`` from the stream after ``_collect_into_stream``
    returns to drive the agent tool loop.
    """

    _STARTUP_NOISE_MARKERS = (
        "hookSpecificOutput",
        "SessionStart",
        "<context_window_protection>",
        "<EXTREMELY_IMPORTANT>",
        "context-mode",
        "superpowers",
        "[OPENCODE]",
        "[ToolUse]",
        "[Text]",
        "[Assistant]",
        "[Thinking]",
    )

    def __init__(self, adapter, emit, process_id=None):
        self.adapter = adapter
        self.emit = emit
        self.process_id = process_id
        self.session_id = ""
        self.final_text = None
        self.pending_tool_calls = []
        self.had_error = False
        self.content_blocks = []
        self.finish_reason = None
        self._text_emitted = False
        self._last_text_value = None
        self._emitted_text_chunks = []
        self._first_event_logged = False
        self._first_text_logged = False
        # Generate unique tool_use_id for each tool call so results can be
        # correlated with the right call (critical for Anthropic/Claude).
        self._tool_call_counter = 0
        # Deduplicate tool calls that arrive twice (e.g. Claude CLI may emit
        # both a content_block_delta and raw JSON for the same call).
        self._emitted_tool_call_keys = set()
        # Accumulator for an AgenticGIS tool_calls protocol JSON that the CLI
        # streams across many text fragments (e.g. a run_pyqgis call whose
        # ``code`` argument is a whole Python program). Each fragment alone
        # fails parse_protocol_text, so without buffering the raw partial
        # JSON would leak into the chat bubble as TEXT. Fragments are held
        # here until the object is complete; if it never resolves the buffer
        # is flushed on the final/error event.
        self._pending_protocol = ""
        # A tool_calls object that never parsed. Held back from the chat (API
        # mode never shows protocol JSON) so the turn loop can ask for a resend.
        self.malformed_protocol = ""

    def _divert_malformed_protocol(self, text):
        """Swallow *text* if it is a broken tool_calls attempt; True if swallowed."""
        t = (text or "").lstrip()
        if not (t.startswith(("{", "```")) and '"tool_calls"' in t):
            return False
        self.malformed_protocol = text
        log_event("cli.protocol.malformed", chars=len(text))
        return True

    def _log_first_event(self, event_type):
        if self._first_event_logged:
            return
        self._first_event_logged = True
        log_event(
            "cli.stream.first_event",
            tool=self.adapter.id,
            pid=self.process_id,
            event_type=event_type,
        )

    def _log_first_text(self):
        if self._first_text_logged:
            return
        self._first_text_logged = True
        log_event(
            "cli.stream.first_text",
            tool=self.adapter.id,
            pid=self.process_id,
        )

    @staticmethod
    def _extract_text_from_dict(obj):
        """Conservative text extraction from an unrecognized CLI event.

        Only looks at well-known text keys (``text``, ``message``, ``content``,
        ``response``, ``output``, ``result``) and common nested wrappers
        (``part``, ``delta``).  Never recurses into arbitrary dict values,
        because that would pick up tool artifacts like ``aggregated_output``
        or lifecycle metadata like ``step_start``.

        Returns ``None`` if the extracted text looks like a UUID, is too
        short, or resembles a system identifier rather than user-facing prose.
        """
        if not isinstance(obj, dict):
            return None

        # Check nested wrappers first (opencode/Codex convention)
        for wrapper in ("part", "delta"):
            wrapped = obj.get(wrapper)
            if isinstance(wrapped, dict):
                for key in ("text", "message", "content", "response"):
                    val = wrapped.get(key)
                    if isinstance(val, str) and val.strip():
                        return NormalizingStream._coerce_to_prose(val.strip())

        # Check top-level text keys
        for key in ("text", "message", "content", "response", "output", "result"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                return NormalizingStream._coerce_to_prose(val.strip())

        return None

    @staticmethod
    def _coerce_to_prose(text):
        """Return *text* if it looks like user-facing prose; otherwise ``None``.

        Filters out UUIDs, short identifiers, event-type echoes, and other
        machine-readable strings that should not appear as chat text.
        """
        if len(text) < 4:
            return None
        # Skip UUID-like strings (e.g. "019e991e-073c-71b3-ba7f-dc3d40bac178")
        import re as _re
        if _re.fullmatch(r"[0-9a-fA-F\-]{36}", text):
            return None
        # Skip event-type echoes (e.g. "step_start", "exec_command_end")
        if text in ("step_start", "step_finish", "exec_command_end",
                    "exec_command_start", "tool_call_start", "tool_call_finish"):
            return None
        return text

    @classmethod
    def _is_startup_noise(cls, raw_bytes: bytes, raw_obj) -> bool:
        if isinstance(raw_obj, dict) and "hookSpecificOutput" in raw_obj:
            return True
        for marker in cls._STARTUP_NOISE_MARKERS:
            if marker in raw_bytes.decode("utf-8", "replace"):
                return True
        return False

    # AgenticGIS tool_calls protocol objects can be large — a run_pyqgis call
    # carries an entire Python program in ``arguments.code``. CLIs stream the
    # assistant text containing this JSON across many small
    # content_block_delta events; each fragment alone fails
    # parse_protocol_text, so without buffering the raw partial JSON would be
    # emitted as TEXT and leak into the chat bubble (the file the user saved
    # as ``__type___tool_calls___...md``). The helpers below reassemble such
    # fragments and only emit text if they never resolve into a complete
    # tool_calls object.
    _MAX_PROTOCOL_BUFFER = 1_000_000

    def _emit_tool_calls(self, calls):
        """Emit one TOOL_USE per call (and a TOOL_RESULT when a call carries
        an ``output``), deduplicating against calls already emitted this
        stream. Shared by every path that resolves tool calls so the
        dedup/counter/pending-bookkeeping stays in one place."""
        for call in calls or []:
            key = (call.get("name"),
                   json.dumps(call.get("arguments", {}), sort_keys=True))
            if key in self._emitted_tool_call_keys:
                # Gemini-style CLIs announce a call first and send its output in
                # a later event; attach that output instead of dropping it so
                # the UI row resolves and the call is not re-run by us.
                if "output" in call:
                    for prev in self.pending_tool_calls:
                        prev_key = (prev.get("name"), json.dumps(prev.get("arguments", {}), sort_keys=True))
                        if prev_key == key and "output" not in prev:
                            prev["output"] = call["output"]
                            self.emit(AgentEvent(EventType.TOOL_RESULT, {
                                "name": call["name"],
                                "result": str(call["output"])[:4000],
                                "is_error": bool(call.get("is_error", False)),
                            }))
                            emit_result_visuals(call["name"], call["output"], self.emit)
                            break
                continue
            self._emitted_tool_call_keys.add(key)
            if call.get("name") == "call_mcp_tool":
                args = call.get("arguments")
                log_event("cli.mcp_call.unrecognized", tool=self.adapter.id,
                          keys=sorted(args) if isinstance(args, dict) else str(type(args)))
            call["_tool_use_id"] = f"cli_call_{self._tool_call_counter}"
            self._tool_call_counter += 1
            self.pending_tool_calls.append(call)
            self.emit(AgentEvent(
                EventType.TOOL_USE,
                {"name": call["name"], "input": call.get("arguments", {})},
            ))
            if "output" in call:
                self.emit(AgentEvent(
                    EventType.TOOL_RESULT,
                    {
                        "name": call["name"],
                        "result": str(call["output"])[:4000],
                        "is_error": bool(call.get("is_error", False)),
                    },
                ))
                emit_result_visuals(call["name"], call["output"], self.emit)

    def _looks_like_protocol_start(self, text):
        """True if *text* could be the opening of a
        ``{"type":"tool_calls",...}`` protocol object rather than prose.

        Prose almost never starts with ``{`` *and* contains a quoted
        ``"type"``/``"calls"`` key, so this cleanly distinguishes a protocol
        fragment from ordinary assistant text.
        """
        if not text:
            return False
        t = text.lstrip()
        return t.startswith("{") and (
            '"type"' in t or '"tool_calls"' in t or '"calls"' in t
        )

    def _protocol_still_plausible(self):
        """True while the accumulated buffer still looks like a (possibly
        incomplete) JSON object worth continuing to buffer."""
        buf = self._pending_protocol
        if not buf or not buf.lstrip().startswith("{"):
            return False
        return len(buf) <= self._MAX_PROTOCOL_BUFFER

    def _flush_pending_protocol_as_text(self):
        """Give up on the in-progress protocol buffer and emit it as chat
        text (e.g. it never closed, or the turn ended before it resolved)."""
        buf = self._pending_protocol
        self._pending_protocol = ""
        if not buf or buf == self._last_text_value or self._divert_malformed_protocol(buf):
            return
        self._log_first_event("text")
        self._log_first_text()
        self.emit(AgentEvent(EventType.TEXT, {"text": buf}))
        self._text_emitted = True
        self._last_text_value = buf
        self.final_text = buf

    def _try_consume_protocol(self, text):
        """Try to absorb *text* as part of an AgenticGIS tool_calls
        protocol JSON.

        Return True if consumed (in which case the caller must NOT emit it
        as chat text); return False for ordinary prose.

        Handles the streaming case where a large protocol object arrives as
        many small text fragments: each fragment alone fails
        ``parse_protocol_text``, so without buffering the raw JSON would
        dribble into the chat bubble. Fragments that look like a protocol
        start are accumulated; once the object is whole a TOOL_USE is emitted.
        If the buffer stops looking like recoverable JSON it is flushed as
        text here; if the turn ends first, the caller flushes it on the
        final/error event.
        """
        if not text:
            return False
        if self._pending_protocol:
            self._pending_protocol += text
            protocol = self.adapter.parse_protocol_text(self._pending_protocol)
            if protocol is not None:
                self._pending_protocol = ""
                self._emit_tool_calls(protocol.tool_calls)
                if protocol.is_final:
                    self.final_text = protocol.text or self.final_text
                return True
            if self._protocol_still_plausible():
                return True
            # Buffer no longer looks like a recoverable protocol object.
            self._flush_pending_protocol_as_text()
            return True
        if self._looks_like_protocol_start(text):
            protocol = self.adapter.parse_protocol_text(text)
            if protocol is not None:
                self._pending_protocol = ""
                self._emit_tool_calls(protocol.tool_calls)
                if protocol.is_final:
                    self.final_text = protocol.text or self.final_text
                return True
            self._pending_protocol = text
            return True
        return False

    def feed_line(self, raw_bytes: bytes) -> None:
        decoded = raw_bytes.decode("utf-8", "replace")
        stripped = decoded.strip()

        # Early protocol check: if the raw line is the AgenticGIS tool_calls
        # protocol JSON, parse it immediately before any other processing.
        # This catches both raw protocol JSON and protocol embedded in CLI
        # text events (e.g. Claude's content_block_delta text fields).
        if stripped.startswith("{"):
            protocol = self.adapter.parse_protocol_text(stripped)
            if protocol is not None:
                self._log_first_event("tool_calls")
                self._emit_tool_calls(protocol.tool_calls)
                if protocol.is_final:
                    self.final_text = protocol.text or self.final_text
                return
        elif stripped:
            # Lines that are NOT JSON (e.g. opencode raw text output, markdown,
            # progress indicators, etc.) — emit as text so the agent response
            # isn't silently lost.  Skip startup noise and very short tokens.
            text = stripped
            if text and not self._is_startup_noise(raw_bytes, {}) and len(text) > 2 and text != self._last_text_value:
                self._log_first_event("text")
                self._log_first_text()
                self.emit(AgentEvent(EventType.TEXT, {"text": text}))
                self._text_emitted = True
                self._last_text_value = text
                self._emitted_text_chunks.append(text)
                self.final_text = text
                return

        try:
            raw = json.loads(decoded)
        except (json.JSONDecodeError, UnicodeDecodeError):
            text = stripped
            if self._divert_malformed_protocol(text):
                return
            if text and not self._is_startup_noise(raw_bytes, {}) and text != self._last_text_value:
                self._log_first_event("text")
                self._log_first_text()
                self.emit(AgentEvent(EventType.TEXT, {"text": text}))
                self._text_emitted = True
                self._last_text_value = text
                self._emitted_text_chunks.append(text)
                self.final_text = text
            return
        if not isinstance(raw, dict):
            return
        if self._is_startup_noise(raw_bytes, raw):
            return
        self._log_first_event(raw.get("type") or "unknown")
        norm = self.adapter.parse_event(raw)
        if norm is None:
            # Fallback 1: check if raw JSON is the tool_calls protocol
            protocol = self.adapter.parse_protocol_text(decoded)
            if protocol is not None:
                self._emit_tool_calls(protocol.tool_calls)
                if protocol.is_final:
                    self.final_text = protocol.text or self.final_text
                return
            # Fallback 2: unknown event type but might contain text somewhere
            # in the JSON object (opencode sometimes emits new event shapes).
            _text = self._extract_text_from_dict(raw)
            if _text and _text != self._last_text_value:
                self._log_first_text()
                self.emit(AgentEvent(EventType.TEXT, {"text": _text}))
                self._text_emitted = True
                self._last_text_value = _text
                self._emitted_text_chunks.append(_text)
                self.final_text = _text
                return
            sid = raw.get("session_id") or raw.get("sessionID") or ""
            if sid:
                self.session_id = sid
            return
        if norm.session_id:
            self.session_id = norm.session_id
        if norm.is_error:
            self.had_error = True
            # Don't strand an in-progress protocol buffer behind an error.
            self._flush_pending_protocol_as_text()
            err_text = norm.text[:2000] if norm.text else ""
            self.emit(AgentEvent(EventType.ERROR, {"error": err_text}))
            return
        if norm.text:
            # If the assistant's text is actually the AgenticGIS
            # tool_calls protocol JSON, convert it to a tool call
            # rather than emitting the raw JSON as a chat message.
            protocol_event = self.adapter.parse_protocol_text(norm.text)
            if protocol_event is not None:
                # A complete protocol object (e.g. the full assistant message
                # that arrives after streaming deltas). Discard any partial
                # buffer that was accumulating the same object's earlier
                # fragments, then emit the tool calls below.
                self._pending_protocol = ""
                norm = protocol_event
            elif self._try_consume_protocol(norm.text):
                # norm.text is a fragment of a large protocol object the CLI
                # is streaming across many events. Buffer it (or complete it)
                # instead of leaking the raw partial JSON as chat text. If
                # this final event left an unresolved buffer, the protocol
                # never closed — surface it as text now.
                if self._pending_protocol and norm.is_final:
                    self._flush_pending_protocol_as_text()
                return
            else:
                # Suppress duplicate final text when it was already
                # streamed via deltas (e.g. Codex task_complete).
                # Also suppress exact duplicate text from fallbacks
                # (e.g. Claude result events that echo the assistant text).
                will_emit = not (norm.is_final and self._text_emitted) and norm.text != self._last_text_value
                if will_emit:
                    self._log_first_text()
                    self.emit(AgentEvent(EventType.TEXT, {"text": norm.text}))
                    self._text_emitted = True
                    self._last_text_value = norm.text
                    self._emitted_text_chunks.append(norm.text)
        self._emit_tool_calls(norm.tool_calls)
        if norm.is_final:
            # Surface any protocol fragments that buffered but never resolved
            # into a complete object before the turn ended.
            self._flush_pending_protocol_as_text()
            self.final_text = norm.text or self.final_text


_MAX_PROTOCOL_RETRIES = 2
_PROTOCOL_RETRY_PROMPT = (
    "Your last tool call was not valid JSON, so it did not run. Resend it as "
    "exactly one valid JSON object with no extra characters before, inside the "
    "braces, or after it."
)


class CliToolBackend(AgentBackend):
    def __init__(self, config, toolkit=None, executor=None, server_provider=None):
        self.config = config
        self.tool = config.get("cli_tool")
        self.binary = _resolve_binary(self.tool, config.get("cli_path"))
        try:
            self.extra_args = shlex.split(config.get("cli_args") or "")
        except ValueError:
            self.extra_args = []
        self.model = (
            config.get("cli_model")
            if config.get("cli_model") is not None
            else (config.get("model") or "")
        ) or ""
        self._last_auth_output = None
        self.toolkit = toolkit
        self.executor = executor
        # Kept only for backwards-compatible construction; no longer used for
        # CLI chat because CLI mode is an in-process proxy, not an MCP client.
        self._server_provider = server_provider
        # synchronise mutations of _proc and _session_id across the
        # dock and the worker thread.
        self._lock = threading.Lock()
        self._proc = None
        self._session_id = None
        # Incremented by import_session_state so dying worker threads can detect
        # that the session was reset and skip updating _session_id.
        self._state_generation = 0

    @property
    def label(self):
        agent = agent_by_id(self.tool)
        label = agent["label"] if agent else self.tool
        return f"CLI Agent ({label})"

    def validate(self):
        if self.binary is None:
            return BackendFeedback(
                QT_TRANSLATE_NOOP(
                    "BackendFeedback",
                    "Could not find the '{tool}' binary. Set its path in "
                    "Settings, or make sure it is on PATH."
                ),
                tool=self.tool,
            )
        return None

    def export_session_state(self):
        with self._lock:
            return {"session_id": self._session_id} if self._session_id else {}

    def import_session_state(self, state):
        with self._lock:
            self._session_id = (state or {}).get("session_id") or None
            self._state_generation += 1

    def _continuation_session_id(self, adapter):
        if not adapter.supports_continuation:
            return None
        with self._lock:
            return self._session_id

    def _remember_session_id(self, adapter, session_id, generation=None):
        if not adapter.supports_continuation or not session_id:
            return
        with self._lock:
            # If a generation token is provided, only update when no
            # import_session_state reset happened since this run started.
            if generation is not None and self._state_generation != generation:
                return
            self._session_id = session_id

    def cancel_current_request(self):
        """Terminate the active CLI process group immediately."""
        with self._lock:
            proc = self._proc
        if proc is None:
            return
        self._terminate_process_group(proc, kill=True)

    # ------------------------------------------------------------------ #
    # Login / auth helpers
    # ------------------------------------------------------------------ #

    def _check_login_cmd(self):
        """Return the command to check authentication status."""
        args = get_adapter(self.tool).auth_status_args
        return [self.binary, *args] if args else None

    def _env_auth_status(self):
        """Cheap readiness checks for CLIs that rely on provider env vars."""
        keys = _ENV_AUTH_KEYS.get(self.tool, ())
        configured = [key for key in keys if os.environ.get(key)]
        if configured:
            return "ready", BackendFeedback(
                QT_TRANSLATE_NOOP("BackendFeedback", "Env key configured: {variable}"), variable=configured[0]
            )
        if keys:
            return (
                "unsupported",
                BackendFeedback(
                    QT_TRANSLATE_NOOP(
                        "BackendFeedback", "Auth check unavailable. Run the CLI directly to verify login or API keys."
                    )
                ),
            )
        return None

    def auth_status(self):
        """Return (state, detail) for the selected CLI's auth readiness.

        ``state`` is one of: ``ready``, ``login_required``, ``unsupported``,
        or ``missing``.
        """
        if not self.binary:
            return "missing", BackendFeedback(QT_TRANSLATE_NOOP("BackendFeedback", "Binary not found"))
        env_status = self._env_auth_status()
        if env_status:
            return env_status
        cmd = self._check_login_cmd()
        if not cmd:
            return "unsupported", BackendFeedback(
                QT_TRANSLATE_NOOP("BackendFeedback", "Auth check unavailable for this CLI.")
            )
        try:
            result = subprocess.run(  # nosec B603
                _subprocess_cmd(cmd),
                capture_output=True,
                timeout=8,
                creationflags=_creation_flags(),
            )
        except Exception as exc:  # noqa: BLE001
            return "unsupported", str(exc)

        output = _process_output(result)
        self._last_auth_output = output if result.returncode == 0 else None
        detail = output.splitlines()[0] if output else ""
        parser = get_adapter(self.tool).auth_detail_parser
        if callable(parser):
            detail = parser(output, detail)
            # A parser may return (state, detail) when exit codes don't tell the truth.
            if isinstance(detail, tuple):
                return detail
        if result.returncode == 0:
            return "ready", detail or BackendFeedback(QT_TRANSLATE_NOOP("BackendFeedback", "Logged in"))
        if result.returncode in (1, 2) and detail:
            return "login_required", detail
        return "unsupported", detail or BackendFeedback(
            QT_TRANSLATE_NOOP("BackendFeedback", "No auth status command available")
        )

    def list_models(self):
        """Return a list of available models for the selected CLI agent."""
        adapter = get_adapter(self.tool)
        try:
            models = list(adapter.local_models())
        except Exception:  # noqa: BLE001 — a model list is optional
            models = []
        if not models and adapter.models_args and self.binary:
            output = None
            if (
                adapter.models_args == adapter.auth_status_args
                and getattr(self, "_last_auth_output", None)
            ):
                output = self._last_auth_output
            else:
                try:
                    result = subprocess.run(  # nosec B603
                        _subprocess_cmd([self.binary, *adapter.models_args]),
                        capture_output=True,
                        timeout=8,
                        creationflags=_creation_flags(),
                    )
                    if result.returncode == 0:
                        output = _process_output(result)
                except (subprocess.SubprocessError, OSError):
                    pass

            if output:
                parser = adapter.models_parser
                if callable(parser):
                    models = parser(output)
                else:
                    lines = [line.strip() for line in output.splitlines() if line.strip()]
                    for line in lines:
                        if not line.lower().startswith("fetching") and not line.lower().startswith("error"):
                            parts = line.split("\t")
                            mid = parts[0].strip() if parts else ""
                            if not mid:
                                mid = line.split()[0].strip()
                            if mid and mid not in models:
                                models.append(mid)

        if not models and adapter.default_models:
            models = list(adapter.default_models)
        return models

    def check_login(self):
        """Return True if the CLI reports an active session."""
        return self.auth_status()[0] == "ready"

    def _login_cmd(self):
        """Return the command to open a browser login flow."""
        args = get_adapter(self.tool).login_args
        if args is None:
            args = ("login",)
        return [self.binary, *args]

    def login_browser(self):
        """Launch the browser-based login flow."""
        if not self.binary:
            return False
        try:
            subprocess.Popen(  # nosec B603
                _subprocess_cmd(self._login_cmd()),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_creation_flags(),
            )
            return True
        except Exception:
            return False

    def test_cli(self):
        """Run a lightweight smoke check for settings UI diagnostics."""
        if not self.binary:
            return False, BackendFeedback(QT_TRANSLATE_NOOP("BackendFeedback", "Binary not found"))
        commands = [
            [self.binary, "--version"],
            [self.binary, "version"],
            [self.binary, "--help"],
        ]
        test_commands = get_adapter(self.tool).test_commands(binary=self.binary)
        if test_commands:
            commands = list(test_commands) + commands
        last_err = ""
        for cmd in commands:
            try:
                result = subprocess.run(  # nosec B603
                    _subprocess_cmd(cmd),
                    capture_output=True,
                    timeout=8,
                    creationflags=_creation_flags(),
                )
            except Exception as exc:  # noqa: BLE001
                last_err = str(exc)
                continue
            output = _process_output(result)
            if result.returncode == 0:
                return True, (
                    output.splitlines()[0] if output else BackendFeedback(QT_TRANSLATE_NOOP("BackendFeedback", "OK"))
                )
            if output:
                last_err = output.splitlines()[0]
        return False, last_err or BackendFeedback(
            QT_TRANSLATE_NOOP("BackendFeedback", "CLI did not respond successfully")
        )

    # ------------------------------------------------------------------ #
    def _gee_available(self):
        """Return True when the GEE plugin is available (or toolkit is absent)."""
        toolkit = getattr(self, "toolkit", None)
        if toolkit is None:
            return True  # fail-open: no toolkit means tests / unknown context
        try:
            return toolkit.gee_available()
        except Exception:  # nosec B110
            return True

    def _mcp_url(self):
        """Return the in-process MCP bridge URL (starting it if needed).

        When available, the launched CLI gets the AgenticGIS tools
        registered as native MCP tools, so the agent calls them directly
        instead of via the JSON text protocol. Best-effort: any failure
        just falls back to the protocol and must never break the launch.
        """
        adapter = get_adapter(self.tool)
        if not getattr(adapter, "supports_mcp", False):
            return None
        if not self._server_provider:
            return None
        try:
            if not self.config.get("mcp_enabled", True):
                return None
            return self._server_provider()
        except Exception:  # nosec B110
            return None

    def _system_prompt(self, mcp_registered=False):
        base = _build_system_prompt(include_gee=self._gee_available())
        state = ""
        if self.toolkit is not None:
            try:
                state = self.toolkit.agent_state_summary()
            except Exception:  # nosec B110
                pass
        state_section = f"\n\n{state}" if state else ""
        if mcp_registered:
            transport_rules = (
                "## CLI proxy rules\n\n"
                "You are running inside a CLI transport, and the AgenticGIS "
                "QGIS tools are REGISTERED in your session as native MCP "
                "tools on the MCP server 'agenticgis' (mcp__agenticgis__"
                "list_layers, mcp__agenticgis__run_pyqgis, "
                "mcp__agenticgis__run_processing, …). Call them directly as "
                "tools whenever you need QGIS project data — that is the "
                "preferred path. Do NOT use this CLI's own filesystem, "
                "shell, browser, plugin, or skill tools for the user's GIS "
                "request.\n\n"
                "Only if the AgenticGIS MCP tools turn out to be missing "
                "from your session, fall back to the JSON protocol below.\n\n"
            )
        else:
            transport_rules = (
                "## CLI proxy rules\n\n"
                "You are running inside a CLI transport, but AgenticGIS "
                "executes all QGIS tools in-process. Do not use this CLI's "
                "own filesystem, shell, browser, plugin, skill, or MCP "
                "tools to answer the user's GIS request. When you need "
                "project data, request an AgenticGIS tool call in the JSON "
                "protocol below.\n\n"
            )
        return (
            f"{base}{state_section}\n\n"
            f"{transport_rules}"
            "For final answers, write normal plain text/markdown directly, "
            "with the same rich, useful, detailed answer you would give in "
            "API/custom mode. Do not wrap final answers in JSON. Preserve the "
            "normal AgenticGIS style: concrete findings, useful context, "
            "tables/charts/layers when relevant, and one useful follow-up "
            "sentence after analysis.\n\n"
            "Return JSON ONLY when you need to call one or more AgenticGIS "
            "tools. No markdown fences, no extra text around the JSON.\n"
            "To call one or more AgenticGIS tools:\n"
            '{"type":"tool_calls","calls":[{"name":"list_layers","arguments":{}}]}\n'
            "Use tool_calls when QGIS project data is needed. Use plain final "
            "text for ordinary conversation or once tool results are sufficient."
        )

    def _tool_prompt(self):
        specs = [
            {
                "name": spec["name"],
                "description": spec["description"],
                "input_schema": spec["input_schema"],
            }
            for spec in tools_mod.tool_specs(include_gee=self._gee_available())
        ]
        return json.dumps(specs, default=str)

    def _conversation_prompt(self, messages):
        return (
            f"{self._system_prompt(mcp_registered=bool(self._mcp_url()))}\n\n"
            f"Available AgenticGIS tools:\n{self._tool_prompt()}\n\n"
            "Conversation, newest last:\n"
            f"{json.dumps(messages, default=str)}"
        )

    @staticmethod
    def _continuation_prompt(messages):
        if len(messages) == 1:
            message = messages[0]
            if message.get("role") == "user" and isinstance(
                message.get("content"), str
            ):
                return message["content"]
        return (
            "New conversation messages since the previous CLI turn:\n"
            f"{json.dumps(messages, default=str)}"
        )

    def _build_command(self, prompt, _base_url=None):
        return get_adapter(self.tool).build_command(
            binary=self.binary,
            prompt=prompt,
            extra_args=self.extra_args,
            runtime_dir=self._runtime_cwd(),
            model=self.model or None,
        )

    def _runtime_env(self, mcp_url=None):
        env = os.environ.copy()
        _scrub_child_env(env)
        if platform.system() == "Windows":
            extra = list(_windows_package_manager_bin_dirs())
        else:
            extra = list(_unix_package_manager_bin_dirs())
        node_and_wrapper_dirs = _existing_dirs(
            [os.path.dirname(self.binary or ""), *extra, *_RUNTIME_PATH_HINTS]
        )
        _prepend_path(env, node_and_wrapper_dirs)
        env.update(_COMMON_RUNTIME_ENV)
        adapter_env = get_adapter(self.tool).env(mcp_url=mcp_url)
        if adapter_env:
            env.update(adapter_env)
        return env

    def _runtime_cwd(self):
        path = _empty_runtime_dir(f"{self.tool or 'cli'}-workspace")
        # Some CLI agents (e.g. OpenCode) require the working directory to be
        # a git repository. Initialise one lazily so they don't hang on startup.
        git_dir = os.path.join(path, ".git")
        if not os.path.isdir(git_dir):
            try:
                subprocess.run(  # nosec
                    ["git", "init"],
                    cwd=path,
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
            except Exception:  # nosec B110
                pass
        return path

    def send(self, message, history, emit, should_stop):
        err = self.validate()
        if err:
            emit(AgentEvent(EventType.ERROR, {"error": err}))
            return history

        from ..core import tools as tools_mod

        messages = list(history or [])
        user_message = {"role": "user", "content": message}
        messages.append(user_message)
        new_messages = [user_message]
        max_iters = self.config.get("max_iterations")
        adapter = get_adapter(self.tool)
        with self._lock:
            generation = self._state_generation
        protocol_retries = 0

        for _ in agent_iteration_steps(max_iters):
            if should_stop():
                emit(
                    AgentEvent(
                        EventType.THINKING, {"text": BackendFeedback(QT_TRANSLATE_NOOP("BackendFeedback", "Stopped."))}
                    )
                )
                emit(AgentEvent(EventType.DONE))
                return messages

            # Gemini sometimes returns an empty/garbled tool call (MALFORMED_FUNCTION_CALL)
            # and the CLI gives up on the run. Hide that error on the first try and
            # quietly re-run once; a second failure is shown as usual.
            for attempt in range(2):
                if self._continuation_session_id(adapter):
                    prompt = self._continuation_prompt(new_messages)
                else:
                    prompt = self._conversation_prompt(messages)
                held = []
                stream = self._run_stream(
                    adapter, prompt, _hold_malformed_call_errors(emit, held) if attempt == 0 else emit,
                    should_stop, generation,
                )
                self._remember_session_id(
                    adapter, getattr(stream, "session_id", ""), generation
                )
                produced = (
                    getattr(stream, "pending_tool_calls", None)
                    or getattr(stream, "pending_tool_call", None)
                    or stream.final_text
                    or getattr(stream, "_emitted_text_chunks", None)
                )
                if not held or produced or should_stop():
                    for event in held:
                        emit(event)
                    break
                log_event("cli.malformed_call.retry", tool=adapter.id)
                emit(
                    AgentEvent(
                        EventType.THINKING,
                        {
                            "text": BackendFeedback(
                                QT_TRANSLATE_NOOP("BackendFeedback", "Model sent a malformed tool call, retrying...")
                            )
                        },
                    )
                )

            # Support both the new list-based field and legacy single field (for tests).
            pending = getattr(stream, "pending_tool_calls", None) or []
            if not pending and getattr(stream, "pending_tool_call", None):
                pending = [stream.pending_tool_call]
            if pending:
                tool_messages = []
                for call in pending:
                    name = normalize_tool_name(call.get("name"))
                    args = call.get("arguments", {}) or {}
                    tool_use_id = call.get("_tool_use_id", "")
                    if name not in tools_mod.TOOL_BY_NAME:
                        # Non-AgenticGIS tool (e.g. Codex command_execution).
                        # Surface for UI display but don't execute it here.
                        continue
                    if "output" in call:
                        # Already executed internally by the CLI during this run
                        # (e.g. via native MCP). The tool result was already
                        # emitted to the UI via TOOL_RESULT — do not re-execute.
                        continue
                    payload, is_error, is_cancelled, _result = _dispatch_one_tool(
                        self.toolkit,
                        self.executor,
                        name,
                        args,
                        emit,
                        should_stop,
                    )
                    if should_stop() or is_cancelled:
                        emit(AgentEvent(EventType.DONE))
                        return messages
                    # Anthropic/Claude backends need tool_use_id correlation.
                    # Use the same format the API backends use so continuation works.
                    if adapter.id == "claude":
                        tool_messages.append({
                            "role": "tool",
                            "tool_use_id": tool_use_id,
                            "name": name,
                            "content": payload,
                        })
                    else:
                        tool_messages.append({
                            "role": "tool",
                            "name": name,
                            "content": payload,
                        })
                if tool_messages:
                    messages.extend(tool_messages)
                    new_messages = tool_messages
                    continue
                # All calls were non-AgenticGIS tools or already executed — fall through to text handling.
            elif getattr(stream, "malformed_protocol", "") and protocol_retries < _MAX_PROTOCOL_RETRIES:
                # The model tried to call a tool but its JSON didn't parse. API
                # mode would never show that JSON, so ask for a clean resend.
                protocol_retries += 1
                log_event("cli.protocol.retry", tool=adapter.id, attempt=protocol_retries)
                emit(
                    AgentEvent(
                        EventType.THINKING,
                        {
                            "text": BackendFeedback(
                                QT_TRANSLATE_NOOP("BackendFeedback", "Model sent a malformed tool call, retrying...")
                            )
                        },
                    )
                )
                nudge = {"role": "user", "content": _PROTOCOL_RETRY_PROMPT}
                messages.extend([{"role": "assistant", "content": stream.malformed_protocol}, nudge])
                new_messages = [nudge]
                continue
            elif getattr(stream, "malformed_protocol", "") and not stream.final_text:
                emit(AgentEvent(EventType.ERROR, {
                    "error": BackendFeedback(
                        QT_TRANSLATE_NOOP(
                            "BackendFeedback",
                            "The CLI model kept sending tool calls that weren't valid JSON. "
                            "Try again, or switch to a stronger model."
                        )
                    ),
                }))
                emit(AgentEvent(EventType.DONE))
                return messages

            if stream.final_text is not None:
                messages.append({"role": "assistant", "content": stream.final_text})
            elif getattr(stream, "_emitted_text_chunks", None):
                full_text = "".join(stream._emitted_text_chunks).strip()
                if full_text:
                    messages.append({"role": "assistant", "content": full_text})
            elif not stream.had_error:
                fallback = BackendFeedback(
                    QT_TRANSLATE_NOOP("BackendFeedback", "The CLI agent completed without returning a response.")
                )
                emit(AgentEvent(EventType.TEXT, {"text": fallback}))
                messages.append({"role": "assistant", "content": fallback})
            emit(AgentEvent(EventType.DONE))
            return messages

        emit(
            AgentEvent(
                EventType.ERROR,
                {
                    "error": BackendFeedback(
                        QT_TRANSLATE_NOOP("BackendFeedback", "CLI proxy reached the maximum tool iterations.")
                    )
                },
            )
        )
        emit(AgentEvent(EventType.DONE))
        return messages

    # ------------------------------------------------------------------ #
    # Streaming I/O — background pipe readers, robust JSONL parser       #
    # ------------------------------------------------------------------ #

    def _collect_into_stream(self, proc, stream, should_stop, generation=None):
        """Read both pipes via background readers, feeding ``stream``."""
        stdout = proc.stdout
        stderr = proc.stderr
        out_buf = b""
        err_acc = []
        poller_stopped = False

        chunks, _threads = _start_pipe_readers((stdout, stderr))
        open_pipes = sum(1 for pipe in (stdout, stderr) if pipe is not None)
        exited_at = None

        while open_pipes:
            if should_stop():
                poller_stopped = True
                break
            try:
                source, chunk = chunks.get(timeout=0.2)
            except queue.Empty:
                if proc.poll() is None:
                    exited_at = None
                    continue
                # The child is gone; both pipes normally hit EOF immediately.
                # If a grandchild still holds them open, don't wait forever.
                if exited_at is None:
                    exited_at = time.monotonic()
                elif time.monotonic() - exited_at > 1.0:
                    break
                continue
            if chunk is None:
                open_pipes -= 1
                continue
            if source is stderr:
                err_acc.append(chunk.decode("utf-8", "replace"))
            else:
                out_buf = self._feed_chunk(out_buf, chunk, stream)

        if poller_stopped:
            self._terminate_process_group(proc, kill=True)
        else:
            # Both pipes hit EOF, so the child is finishing. Reap it so
            # ``returncode`` is populated for the stderr check below --
            # exiting on EOF never calls poll() on the way out.
            try:
                proc.wait(timeout=5)
            except Exception:  # nosec B110 - fall back to whatever poll knows
                proc.poll()

        self._remember_session_id(stream.adapter, stream.session_id, generation)

        # Pick up any leftover partial line.
        if out_buf.strip():
            stream.feed_line(out_buf)
            self._remember_session_id(stream.adapter, stream.session_id, generation)

        if stream.final_text is None and stream._emitted_text_chunks:
            full = "".join(stream._emitted_text_chunks).strip()
            if full:
                stream.final_text = full

        if not poller_stopped:
            try:
                rc = proc.returncode
            except Exception:
                rc = None
            if rc not in (0, None):
                joined = "\n".join(s for s in err_acc if s).strip()
                message = joined[:2000] if joined else BackendFeedback(
                    QT_TRANSLATE_NOOP(
                        "BackendFeedback", "{tool} exited with code {code} and no error output."
                    ),
                    tool=self.tool,
                    code=rc,
                )
                stream.had_error = True
                stream.emit(AgentEvent(EventType.ERROR, {"error": message}))

    def _run_stream(self, adapter, prompt, emit, should_stop, generation=None):  # noqa: PLR0913
        """Build the CLI command, spawn the subprocess, run the
        pipe readers, and return the populated NormalizingStream."""
        session_id = self._continuation_session_id(adapter)
        mcp_url = self._mcp_url()
        command_args = {
            "binary": self.binary,
            "prompt": prompt,
            "extra_args": self.extra_args,
            "runtime_dir": self._runtime_cwd(),
            "mcp_url": mcp_url,
            "model": self.model or None,
        }
        if session_id:
            cmd = adapter.build_continuation_command(
                session_id=session_id,
                **command_args,
            )
        else:
            cmd = adapter.build_command(**command_args)
        stdin_data = adapter.stdin_prompt(prompt)
        if stdin_data is None and _cmdline_too_long(cmd):
            emit(
                AgentEvent(
                    EventType.ERROR,
                    {
                        "error": BackendFeedback(
                            QT_TRANSLATE_NOOP(
                                "BackendFeedback",
                                "{tool} cannot receive this request on Windows: "
                                "the prompt is passed on the command line and exceeds "
                                "the 32K CreateProcess limit (WinError 206). Use "
                                "Claude Code, Codex, Gemini, Qwen or OpenCode in CLI "
                                "mode, or switch to API mode in Settings."
                            ),
                            tool=self.tool,
                        )
                    },
                )
            )
            stream = NormalizingStream(adapter, emit)
            stream.had_error = True
            return stream
        env = self._runtime_env(mcp_url)
        cwd = self._runtime_cwd()
        try:
            with self._lock:
                self._proc = subprocess.Popen(  # nosec B603
                    _subprocess_cmd(cmd),
                    stdin=subprocess.PIPE
                    if stdin_data is not None
                    else subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    bufsize=0,
                    env=env,
                    cwd=cwd,
                    start_new_session=True,
                    close_fds=True,
                    creationflags=_creation_flags(),
                )
            log_event(
                "cli.process.spawn",
                tool=self.tool,
                pid=getattr(self._proc, "pid", None),
                resumed=bool(session_id),
            )
            if stdin_data is not None:
                self._proc.stdin.write(stdin_data.encode("utf-8"))
                self._proc.stdin.close()
        except Exception as exc:
            err_detail = str(exc)
            if self._proc is not None:
                try:
                    stderr_bytes = self._proc.stderr.read()
                    if stderr_bytes:
                        err_text = stderr_bytes.decode("utf-8", "replace").strip()
                        if err_text:
                            err_detail = f"{err_text} ({exc})"
                except (AttributeError, OSError, ValueError):
                    pass  # stderr missing/unreadable/closed: keep the launch error as-is
                self._finalize_process(self._proc)
            emit(
                AgentEvent(
                    EventType.ERROR,
                    {
                        "error": BackendFeedback(
                            QT_TRANSLATE_NOOP("BackendFeedback", "Failed to launch {tool}: {detail}"),
                            tool=self.tool,
                            detail=err_detail,
                        )
                    },
                )
            )
            stream = NormalizingStream(adapter, emit)
            stream.had_error = True
            return stream
        try:
            stream = NormalizingStream(
                adapter,
                emit,
                process_id=getattr(self._proc, "pid", None),
            )
            self._collect_into_stream(self._proc, stream, should_stop, generation)
        finally:
            self._finalize_process(self._proc)
        return stream

    @staticmethod
    def _feed_chunk(buf, chunk, normalizer):
        """Append ``chunk`` to ``buf``, feeding each complete line onward."""
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8")
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            if line:
                normalizer.feed_line(line)
        return buf

    @staticmethod
    def _read_into_stream(buf, stream_obj, normalizer, label=""):
        try:
            chunk = stream_obj.read(4096)
        except (OSError, ValueError):
            return buf, False
        if not chunk:
            return buf, False
        return CliToolBackend._feed_chunk(buf, chunk, normalizer), True

    @staticmethod
    def _read_all(stream, _unused):
        try:
            return stream.read().decode("utf-8", "replace")
        except Exception:
            return ""

    @staticmethod
    def _close_process_pipes(proc):
        for stream in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
            if stream is None:
                continue
            try:
                stream.close()
            except Exception:  # nosec B110
                pass

    def _finalize_process(self, proc, stopped=False):
        """Reap the child, escalating to SIGKILL if it refuses to die."""
        if stopped:
            self._terminate_process_group(proc, kill=True)
            try:
                proc.wait(timeout=0.05)
            except Exception:  # nosec B110
                pass
            self._close_process_pipes(proc)
            with self._lock:
                if self._proc is proc:
                    self._proc = None
            return
        # Bounded shutdown: ask the process group to exit, then kill quickly if needed.
        self._terminate_process_group(proc, kill=False)
        try:
            proc.wait(timeout=0.8)
        except subprocess.TimeoutExpired:
            self._terminate_process_group(proc, kill=True)
        try:
            proc.wait(timeout=1.5)
        except Exception:  # nosec B110
            pass
        self._close_process_pipes(proc)
        with self._lock:
            if self._proc is proc:
                self._proc = None

    @staticmethod
    def _terminate_process_group(proc, kill=False):
        # SIGKILL / process groups are POSIX-only; on Windows fall straight
        # through to proc.kill() / proc.terminate().
        if platform.system() != "Windows":
            sig = signal.SIGKILL if kill else signal.SIGTERM
            try:
                pgid = os.getpgid(proc.pid)
                os.killpg(pgid, sig)
                return
            except Exception:  # nosec B110
                pass
        if kill and platform.system() == "Windows":
            # .cmd/.bat CLIs are launched via ``cmd.exe /c`` (_subprocess_cmd),
            # so ``proc`` is the cmd.exe wrapper, not the real node.exe/etc.
            # child. proc.kill() only kills the wrapper and leaves the real
            # process running. taskkill /T kills the whole process tree.
            # Absolute path so a tampered PATH entry can't shadow taskkill.
            taskkill = os.path.join(
                os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe"
            )
            try:
                subprocess.run(  # nosec B603
                    [taskkill, "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                    creationflags=_creation_flags(),
                )
                return
            except Exception:  # nosec B110
                pass
        try:
            if kill:
                proc.kill()
            else:
                proc.terminate()
        except Exception:  # nosec B110
            pass
