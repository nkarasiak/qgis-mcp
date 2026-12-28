"""The "Configure MCP clients" dialog and the client-config registry it writes.

Knows where each supported MCP client keeps its config file and what a qgis-mcp
server entry has to look like in it.
"""

import contextlib
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
from pathlib import Path

from qgis.core import QgsApplication, QgsMessageLog, QgsSettings
from qgis.PyQt.QtCore import QSize, QTimer, QUrl
from qgis.PyQt.QtGui import QDesktopServices, QIcon
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from . import toml_edit
from .compat import MSG_CRITICAL, MSG_INFO, TEXT_SELECTABLE_BY_MOUSE
from .constants import (
    DEFAULT_PORT,
    PLUGIN_DIR,
    SETTINGS_PREFIX,
    plugin_version,
    server_archive_url,
)

# What a uvx-launched MCP server announces as its update command. It only helps a
# config that follows main: Apply Config names a release, and that archive is the
# same after any cache clean, so here the config itself is what has to change.
UVX_VERSION_FIX = "uv cache clean qgis-mcp"
UV_INSTALL_URL = "https://docs.astral.sh/uv/getting-started/installation/"


def write_text_atomic(path, text, newline=None):
    """Write *text* to ``path`` through a temporary file, then rename it into place.

    These are the user's own MCP client configs. A write that dies partway (full
    disk, QGIS killed) would otherwise leave one truncated and unparseable, and
    the client would start with no servers at all. Like install.py's writer:
    a symlinked config (dotfile managers) is written through, not replaced by
    a plain file; a 0600 config, which can hold API keys in "env", stays 0600;
    and the first write keeps the original aside as ``<name>.qgis-mcp.bak``,
    never overwritten, so the untouched copy survives any number of Applies.
    """
    path = Path(path).resolve()
    # mkstemp: a name of this write's own, so a concurrent writer of the same
    # config (install.py) never has its staging file replaced or removed under
    # it, and created 0600 rather than with the umask's 0644, so the full config
    # is never readable by others before copymode gives it the original's mode.
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as f:
            f.write(text)
        if path.exists():
            shutil.copymode(path, tmp)
            backup = path.with_name(path.name + ".qgis-mcp.bak")
            if not backup.exists():
                _copy_private(path, backup)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


def _copy_private(path, copy):
    """Copy *path*, never readable by others, half written or over an existing *copy*.

    Another program may be making its first write at the same time. The first
    copy published holds the original, so it has to be the one that stays.
    """
    fd, tmp = tempfile.mkstemp(dir=str(copy.parent), prefix=copy.name + ".", suffix=".tmp")
    os.close(fd)
    try:
        shutil.copy2(path, tmp)
        try:
            os.link(tmp, copy)
        except OSError:  # it exists, or a filesystem without hard links, such as exFAT
            if not copy.exists():
                os.replace(tmp, copy)
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp)


def write_json_atomic(path, data):
    """Write *data* to ``path`` as JSON, see write_text_atomic()."""
    write_text_atomic(path, json.dumps(data, indent=2) + "\n")


def save_entry(path, data, key, entry):
    """Write *entry* as the 'qgis' server under *key* of the config *path*.

    *data* is what load_config() read from it. JSON is written back whole; of a
    TOML file only the entry's own lines change, so its comments stay.
    """
    if path.suffix == ".toml":
        text = _read_text(path) if path.exists() else ""
        if toml_edit.loads(text) != data:
            raise ValueError("the file has just been changed by another program, try again")
        write_text_atomic(path, toml_edit.with_entry(text, key, "qgis", entry), newline="")
        return
    section = config_section(data, key)
    section["qgis"] = entry
    data[key] = section
    write_json_atomic(path, data)


def _read_text(path):
    """A config file's text, line ends as they are and without a BOM."""
    with open(path, encoding="utf-8-sig", newline="") as f:
        return f.read()


def _jsonc_to_json(text):
    """*text* without comments and trailing commas (mirrors install.py's).

    Strings are matched first, so a ``//`` or ``, }`` inside one is kept.
    """
    string = r'("(?:\\.|[^"\\])*")'
    text = re.sub(
        string + r"|/\*.*?\*/|//[^\n]*", lambda m: m.group(1) or "", text, flags=re.DOTALL
    )
    return re.sub(string + r"|,\s*([}\]])", lambda m: m.group(1) or m.group(2), text)


def load_config(path):
    """A client config as ``(dict, plain)``; *plain* is False when it is JSONC.

    Zed's settings.json comes with comments. They can be read, but writing the
    file back would delete them, so callers must not. ``utf-8-sig`` so a BOM a
    Windows editor left is fine. An empty file is an empty config.
    """
    text = _read_text(path)
    if not text.strip():
        return {}, True
    if Path(path).suffix == ".toml":
        return toml_edit.loads(text), True  # save_entry() keeps its comments
    plain = True
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        plain = False
        try:
            data = json.loads(_jsonc_to_json(text))
        except json.JSONDecodeError:
            raise ValueError(f"not valid JSON: {error}") from None
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    return data, plain


def read_json_config(path):
    """A client config as a dict."""
    return load_config(path)[0]


def config_section(data, key):
    """The servers under *key*, {} when absent or null; anything else is refused."""
    section = data.get(key)
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise ValueError(f'"{key}" is not a JSON object')
    return section


def _entry_argv(entry):
    """A server entry's command line as a list (opencode keeps it in one list)."""
    if not isinstance(entry, dict):
        return []
    command, args = entry.get("command"), entry.get("args")
    argv = command if isinstance(command, list) else [command]
    return [a for a in argv + (args if isinstance(args, list) else []) if isinstance(a, str)]


def pinned_release(entry):
    """The server release a uvx entry names, or None."""
    match = re.search(r"/refs/tags/v([0-9][0-9.]*)\.zip", " ".join(_entry_argv(entry)))
    return match.group(1) if match else None


def merged_entry(old, new, port=DEFAULT_PORT, env_key="env"):
    """*new* over the user's own entry *old*, whose other settings stay.

    ``env`` above all: it holds QGIS_MCP_TOKEN, and QGIS_MCP_MODE=restricted.
    An entry for a server reached by url keeps only that.

    *port* is where this QGIS listens. The MCP server assumes 9876, so another
    one has to be written, unless the user says which QGIS to use themselves.
    """
    old = old if isinstance(old, dict) else {}
    kept = old if "command" in old else {k: old[k] for k in (env_key,) if k in old}
    merged = {**kept, **new}
    env = dict(merged[env_key]) if isinstance(merged.get(env_key), dict) else {}
    elsewhere = "QGIS_MCP_HOST" in env or "QGIS_MCP_INSTANCES" in env
    if not elsewhere and (port != DEFAULT_PORT or "QGIS_MCP_PORT" in env):
        env["QGIS_MCP_PORT"] = str(port)
    merged.pop(env_key, None)  # not an object: no client can use it
    if env:
        merged[env_key] = env
    return merged


def entry_problem(entry, env_key="env"):
    """Why a client cannot launch the qgis entry, or None."""
    if entry is None:
        return "Not configured"
    # A server started some other way is reached by "url" ("serverUrl", ...).
    if not isinstance(entry, dict) or not any(k == "command" or "url" in k.lower() for k in entry):
        return "The qgis entry has no command to run"
    # A url entry's env goes unused, and Apply Config would drop the url.
    if "command" in entry and not isinstance(entry.get(env_key), (dict, type(None))):
        return f'The qgis entry\'s "{env_key}" is not a JSON object'
    return None


def _is_dev_checkout(repo_dir):
    """True when the plugin runs from a git clone rather than a Plugin Manager install."""
    return (repo_dir / ".git").exists()


def _client_config_registry(repo_dir):
    """Map client name -> {path, key} (or {print_only}) for MCP config files.

    Shared by the configurator dialog and the stale-config migration check.
    """
    home = Path.home()
    appdata = (
        Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
        if sys.platform == "win32"
        else None
    )

    if sys.platform == "darwin":
        claude_cfg = (
            home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
        )
    elif sys.platform == "win32":
        claude_cfg = appdata / "Claude" / "claude_desktop_config.json"
    else:
        claude_cfg = home / ".config" / "Claude" / "claude_desktop_config.json"

    cursor_cfg = home / ".cursor" / "mcp.json"
    # Windsurf reads ~/.codeium/windsurf/mcp_config.json on every platform.
    windsurf_cfg = home / ".codeium" / "windsurf" / "mcp_config.json"
    # VS Code reads .vscode/mcp.json from the workspace the user has open, which
    # this plugin cannot know. repo_dir is the right guess only on a dev
    # checkout; on a Plugin Manager install it is the QGIS plugins directory, so
    # writing there would report success and configure nothing. Print instead.
    vscode = (
        {"path": repo_dir / ".vscode" / "mcp.json", "key": "servers"}
        if _is_dev_checkout(repo_dir)
        else {
            "print_only": True,
            "hint": "The plugin cannot know which project you have open in VS Code.",
        }
    )

    if sys.platform == "win32":
        zed_cfg = appdata / "Zed" / "settings.json"
    else:
        zed_cfg = home / ".config" / "zed" / "settings.json"

    opencode_cfg = home / ".config" / "opencode" / "opencode.json"

    # Hermes desktop app (Windows) - YAML-based config, handled as print_only
    hermes_cfg = appdata / "Hermes" / "config.yaml" if sys.platform == "win32" and appdata else None

    # Reading TOML takes Python 3.11; without it, show the command to run. Its
    # `mcp add` has no scope flag, unlike Claude Code's (#50).
    codex_cfg = Path(os.environ.get("CODEX_HOME", home / ".codex")) / "config.toml"
    codex = (
        {"path": codex_cfg, "key": "mcp_servers"}
        if toml_edit.tomllib
        else {"print_only": True, "entry_format": "claude_cli", "cli": "codex"}
    )

    # Clients sharing Claude Desktop's mcpServers + command/args schema.
    kimi_cfg = Path(os.environ.get("KIMI_CODE_HOME", home / ".kimi-code")) / "mcp.json"
    antigravity_cfg = home / ".gemini" / "config" / "mcp_config.json"
    gemini_cfg = home / ".gemini" / "settings.json"
    qwen_cfg = home / ".qwen" / "settings.json"
    copilot_cfg = Path(os.environ.get("COPILOT_HOME", home / ".copilot")) / "mcp-config.json"
    lmstudio_cfg = home / ".lmstudio" / "mcp.json"

    return {
        "claude-desktop": {"path": claude_cfg, "key": "mcpServers"},
        "cursor": {"path": cursor_cfg, "key": "mcpServers"},
        "vscode": vscode,
        "windsurf": {"path": windsurf_cfg, "key": "mcpServers"},
        "zed": {"path": zed_cfg, "key": "context_servers"},
        "opencode": {"path": opencode_cfg, "key": "mcp"},
        "claude-code": {"print_only": True, "entry_format": "claude_cli", "cli": "claude"},
        "codex": codex,
        "hermes": {"print_only": True, "entry_format": "hermes", "hermes_cfg": hermes_cfg},
        "kimi": {"path": kimi_cfg, "key": "mcpServers"},
        "antigravity": {"path": antigravity_cfg, "key": "mcpServers"},
        "gemini": {"path": gemini_cfg, "key": "mcpServers"},
        "qwen": {"path": qwen_cfg, "key": "mcpServers"},
        "copilot-cli": {"path": copilot_cfg, "key": "mcpServers"},
        "lmstudio": {"path": lmstudio_cfg, "key": "mcpServers"},
        # Mistral Vibe: `vibe mcp add` writes ~/.vibe/config.toml; the dialog prints the
        # command and the TOML block, since Vibe Desktop ships no `vibe` command.
        # (The plugin cannot import install.py, so the command building is duplicated.)
        "vibe": {
            "print_only": True,
            "entry_format": "vibe_cli",
            "cli": "vibe",
            "hint": "Run the command below or paste the TOML block, then start a new Vibe session.",
        },
    }


def _qgis_entry_command_args(entry):
    """Return (command, args) for a 'qgis' server entry."""
    if not isinstance(entry, dict):
        return None, []
    cmd = entry.get("command")
    return cmd, entry.get("args", [])


def _refresh_flag_index(args):
    """Where args say "--refresh-package qgis-mcp", None when they do not."""
    for i, arg in enumerate(args[:-1]):
        if arg == "--refresh-package" and args[i + 1] == "qgis-mcp":
            return i
    return None


def _qgis_entry_has_refresh(entry):
    """True when a remote uvx 'qgis' entry has --refresh-package (fails offline)."""
    command, args = _qgis_entry_command_args(entry)
    if command != "uvx" or not isinstance(args, list) or "qgis-mcp-server" not in args:
        return False  # local mode / unknown - leave alone
    return _refresh_flag_index(args) is not None


def _remove_refresh_from_entry(entry):
    """Remove '--refresh-package qgis-mcp' from a uvx 'qgis' entry.

    Only the flat command/args shape exists here - it is what
    ``_qgis_entry_has_refresh`` matched before this is called. Anything else in
    the user's config file is left alone rather than raising in the timer slot
    that calls this.
    """
    args = entry.get("args")
    if not isinstance(args, list):
        return entry
    idx = _refresh_flag_index(args)
    if idx is not None:
        del args[idx]
        del args[idx]
    return entry


def vibe_preview_text(command, args, port=DEFAULT_PORT):
    """The `vibe mcp add` line and the TOML block for Mistral Vibe.

    Mirrors install.py's _vibe_command_text() and _vibe_toml_block(); the plugin
    cannot import install.py. Vibe splits its `command` string into words, so a
    path with spaces or quotes is quoted for that, then again for the shell.
    """
    if sys.platform == "win32":
        value = f'"{command}"' if " " in command else command
    else:
        value = shlex.quote(command)
    words = ["vibe", "mcp", "add", "qgis", "--transport", "stdio"]
    if port != DEFAULT_PORT:
        words += ["--env", f"QGIS_MCP_PORT={port}"]
    words += ["--command", value]
    for a in args:
        words += [f"--arg={a}"] if a.startswith("-") else ["--arg", a]
    if sys.platform == "win32":
        # Vibe's own quotes are escaped inside the ones cmd and PowerShell see.
        quoted = (w.replace('"', '\\"') for w in words)
        line = " ".join(f'"{w}"' if " " in w else w for w in quoted)
    else:
        line = shlex.join(words)
    toml_args = ", ".join(json.dumps(a, ensure_ascii=False) for a in args)
    toml = (
        "[[mcp_servers]]\n"
        'name = "qgis"\n'
        'transport = "stdio"\n'
        f"command = {json.dumps(value, ensure_ascii=False)}\n"
        f"args = [{toml_args}]"
    )
    if port != DEFAULT_PORT:
        toml += f'\nenv = {{ QGIS_MCP_PORT = "{port}" }}'
    return f"{line}\n\n{toml}"


class MCPConfiguratorDialog(QDialog):
    def __init__(self, iface, parent=None, server=None, start_server=None, port=DEFAULT_PORT):
        super().__init__(parent)
        self.iface = iface
        # The running QgisMCPServer, when there is one: it knows which MCP server
        # versions have actually connected, which is the only way this dialog can
        # report drift between the two halves.
        self.server = server
        # The toolbar's port, which the server binds when it starts.
        self.port = port
        # Callable that starts the socket server and returns it (or None on
        # failure). Supplied by the plugin, which owns the toolbar state.
        self.start_server = start_server
        self.setWindowTitle("QGIS MCP - Setup & Configurator")
        self.setMinimumSize(600, 500)

        self.repo_dir = Path(__file__).resolve().parent.parent

        self.init_ui()
        self._show_client()

    def init_ui(self):
        self.setStyleSheet(
            "QGroupBox {"
            "  font-weight: bold;"
            "  border: 1px solid palette(mid);"
            "  border-radius: 6px;"
            "  margin-top: 10px;"
            "  padding: 10px 10px 8px 10px;"
            "}"
            "QGroupBox::title {"
            "  subcontrol-origin: margin;"
            "  subcontrol-position: top left;"
            "  left: 8px;"
            "  padding: 0 4px;"
            "}"
        )

        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        layout.setContentsMargins(16, 16, 16, 16)

        # ── Header (logo + title) ────────────────────────────────────
        header = QHBoxLayout()
        header.setSpacing(10)
        logo = QLabel()
        icon_path = os.path.join(PLUGIN_DIR, "icons", "icon.png")
        logo.setPixmap(QIcon(icon_path).pixmap(QSize(44, 44)))
        header.addWidget(logo)
        title_col = QVBoxLayout()
        title_col.setSpacing(1)
        heading = QLabel("QGIS MCP")
        heading.setStyleSheet("font-size: 17px; font-weight: bold;")
        subtitle = QLabel("Connect your AI client to QGIS")
        subtitle.setStyleSheet("color: palette(mid);")
        title_col.addWidget(heading)
        title_col.addWidget(subtitle)
        header.addLayout(title_col)
        header.addStretch()
        layout.addLayout(header)

        # ── Step 1: client + options ─────────────────────────────────
        client_group = QGroupBox("1  ·  AI client")
        client_form = QVBoxLayout(client_group)
        client_form.setSpacing(8)

        client_row = QHBoxLayout()
        client_row.addWidget(QLabel("Client:"))
        self.client_combo = QComboBox()
        self.client_combo.addItems(
            [
                "antigravity",
                "claude-code",
                "claude-desktop",
                "codex",
                "copilot-cli",
                "cursor",
                "gemini",
                "hermes",
                "kimi",
                "lmstudio",
                "opencode",
                "qwen",
                "vibe",
                "vscode",
                "windsurf",
                "zed",
            ]
        )
        self.client_combo.setMinimumWidth(180)
        for client in ("claude-code", self._saved("client", "")):
            self.client_combo.setCurrentText(client)  # an unknown name changes nothing
        self.client_combo.currentTextChanged.connect(self._on_client_selected)
        client_row.addWidget(self.client_combo)

        # Mode selector - only relevant for dev installs with a local clone
        self.mode_combo = QComboBox()
        self.mode_combo.addItems(["Remote (uvx - recommended)", "Local (uv run)"])
        self.mode_combo.setToolTip(
            "Remote: install MCP server on-the-fly via uvx (no clone needed).\n"
            "Local: run MCP server from your git clone via uv."
        )
        if self._is_dev_install() and self._saved("mode", "") == "local":
            self.mode_combo.setCurrentIndex(1)
        self.mode_combo.currentTextChanged.connect(self._on_mode_changed)
        self.mode_combo.setVisible(self._is_dev_install())
        client_row.addWidget(self.mode_combo)
        client_row.addStretch()
        client_form.addLayout(client_row)

        # Refresh toggle - follows `main` with `--refresh-package qgis-mcp`, so uvx
        # re-pulls the latest server on every launch (remote mode only).
        # Unchecked, the server is the release matching this plugin.
        self.refresh_check = QCheckBox("Always pull latest server from GitHub")
        self.refresh_check.setToolTip(
            "Install the server from the main branch and add --refresh-package qgis-mcp,\n"
            "so uvx re-pulls it on every client launch. It may then be newer than the plugin.\n"
            "Warning: requires network at launch - the server fails to start offline.\n"
            "Leave unchecked to install the server release matching this plugin's version\n"
            "(works offline once cached; click Apply again after updating the plugin)."
        )
        self.refresh_check.toggled.connect(self._on_refresh_toggled)
        client_form.addWidget(self.refresh_check)

        self.autostart_check = QCheckBox("Start MCP server automatically when QGIS opens")
        self.autostart_check.setToolTip(
            "Launch the MCP server on QGIS startup so an AI agent can reconnect\n"
            "without manually starting it (e.g. after a crash and restart).\n"
            "Ticking this also starts the server now if it is not running."
        )
        self.autostart_check.setChecked(
            QgsSettings().value(f"{SETTINGS_PREFIX}/autostart", False, type=bool)
        )
        self.autostart_check.toggled.connect(self._save_autostart)
        client_form.addWidget(self.autostart_check)

        # Whether the socket server is up. Without it, ticking auto-start looks
        # like nothing happened - the toolbar icon is hidden behind this dialog.
        self.server_label = QLabel()
        client_form.addWidget(self.server_label)
        layout.addWidget(client_group)

        # ── Step 2: configuration preview ────────────────────────────
        preview_group = QGroupBox("2  ·  Configuration")
        preview_box = QVBoxLayout(preview_group)
        preview_box.setSpacing(6)

        self.preview_label = QLabel()
        self.preview_label.setWordWrap(True)
        self.preview_label.setTextInteractionFlags(TEXT_SELECTABLE_BY_MOUSE)
        preview_box.addWidget(self.preview_label)

        preview_row = QHBoxLayout()
        self.preview_edit = QPlainTextEdit()
        self.preview_edit.setReadOnly(True)
        self.preview_edit.setMaximumHeight(160)
        self.preview_edit.setStyleSheet("font-family: monospace;")
        preview_row.addWidget(self.preview_edit)

        copy_col = QVBoxLayout()
        self.copy_btn = QPushButton("Copy")
        self.copy_btn.setFixedWidth(64)
        self.copy_btn.clicked.connect(self._copy_preview)
        copy_col.addWidget(self.copy_btn)
        copy_col.addStretch()
        preview_row.addLayout(copy_col)
        preview_box.addLayout(preview_row)

        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        preview_box.addWidget(self.status_label)

        uv_label = QLabel(
            f'Your AI client starts the server with <a href="{UV_INSTALL_URL}">uv</a>, '
            "which must be installed on this computer."
        )
        uv_label.setWordWrap(True)
        uv_label.setOpenExternalLinks(True)
        preview_box.addWidget(uv_label)

        # Plugin vs MCP server version. The two are installed and updated by
        # different mechanisms (Plugin Manager vs the uvx cache), so drift is
        # normal and invisible unless it is stated somewhere the user looks.
        self.version_label = QLabel()
        self.version_label.setWordWrap(True)
        # The drift message names a command to run; a plain QLabel cannot even be
        # selected, so give it both selection and a one-click copy.
        self.version_label.setTextInteractionFlags(TEXT_SELECTABLE_BY_MOUSE)
        version_row = QHBoxLayout()
        version_row.addWidget(self.version_label, 1)
        self.version_fix_btn = QPushButton("Copy fix")
        self.version_fix_btn.setFixedWidth(80)
        self.version_fix_btn.clicked.connect(self._copy_version_fix)
        self.version_fix_btn.setVisible(False)
        version_row.addWidget(self.version_fix_btn)
        preview_box.addLayout(version_row)
        layout.addWidget(preview_group)

        layout.addStretch()

        # ── Actions ──────────────────────────────────────────────────
        action_row = QHBoxLayout()
        self.apply_btn = QPushButton("Apply Config")
        self.apply_btn.setStyleSheet(
            "QPushButton { background-color: #4CAF50; color: white; font-weight: bold; padding: 6px 16px; border-radius: 4px; }"
            "QPushButton:hover { background-color: #43A047; }"
            "QPushButton:disabled { background-color: #aaa; }"
        )
        self.apply_btn.clicked.connect(self.run_config)
        action_row.addWidget(self.apply_btn)
        action_row.addStretch()
        github_btn = QPushButton("Open GitHub")
        github_btn.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl("https://github.com/nkarasiak/qgis-mcp"))
        )
        action_row.addWidget(github_btn)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        action_row.addWidget(close_btn)
        layout.addLayout(action_row)

    def _is_dev_install(self):
        """True when the plugin is running from a git-cloned repository."""
        return _is_dev_checkout(self.repo_dir)

    def _save_autostart(self, checked):
        """Persist the auto-start preference, and start the server if it is off.

        On a fresh install the server has never been started, so ticking this
        and getting nothing until the next QGIS launch reads as a broken
        checkbox. Unticking only affects the next launch - it does not stop a
        running server, which would be a surprising way to lose a live session.
        """
        QgsSettings().setValue(f"{SETTINGS_PREFIX}/autostart", checked)
        if checked and self.server is None and self.start_server:
            self.server = self.start_server()
            self.refresh_status()

    def _find_uv(self):
        """Return uv executable path, checking common Windows install locations."""
        uv = shutil.which("uv")
        if uv:
            return uv
        if sys.platform == "win32":
            localappdata = Path(os.environ.get("LOCALAPPDATA", ""))
            userprofile = Path(os.environ.get("USERPROFILE", ""))
            candidates = [
                localappdata / "Microsoft" / "WinGet" / "Links" / "uv.exe",
                userprofile / ".local" / "bin" / "uv.exe",
                userprofile / ".cargo" / "bin" / "uv.exe",
            ]
            for p in candidates:
                if p.exists():
                    return str(p)
        return None

    # The dialog is built anew each time it opens, so its choices are kept in the
    # QGIS profile (#102).
    @staticmethod
    def _saved(name, default):
        key = f"{SETTINGS_PREFIX}/configurator/{name}"
        return QgsSettings().value(key, default, type=type(default))

    @staticmethod
    def _save(name, value):
        QgsSettings().setValue(f"{SETTINGS_PREFIX}/configurator/{name}", value)

    def _on_client_selected(self, client):
        self._save("client", client)
        self._show_client()

    def _on_mode_changed(self, mode):
        self._save("mode", "remote" if mode.startswith("Remote") else "local")
        self.refresh_status()

    def _on_refresh_toggled(self, checked):
        self._save("refresh", checked)
        self.refresh_status()

    def _show_client(self):
        """Show the client's own "Always pull latest" choice, so Apply keeps it.

        A client with no entry to read gets the last choice made here.
        """
        entry = self._current_entry()
        if entry is None:
            refresh = self._saved("refresh", False)
        else:
            refresh = "--refresh-package" in _entry_argv(entry)
        self.refresh_check.blockSignals(True)
        self.refresh_check.setChecked(refresh)
        self.refresh_check.blockSignals(False)
        self.refresh_status()

    def _current_entry(self):
        """The selected client's 'qgis' entry, None when it has none to read."""
        info = self._get_client_info(self.client_combo.currentText())
        if info.get("print_only"):
            return None
        try:
            return config_section(read_json_config(info["path"]), info["key"]).get("qgis")
        except (OSError, ValueError):
            return None

    def _port(self):
        """The port this QGIS listens on, or will once started."""
        if self.server is not None:
            return self.server.port
        return self.port

    def _copy_preview(self):
        QgsApplication.clipboard().setText(self.preview_edit.toPlainText())
        self.copy_btn.setText("Copied!")
        QTimer.singleShot(1500, lambda: self.copy_btn.setText("Copy"))

    def _version_fix_commands(self, drifted):
        """The update commands of the drifted servers that run from a checkout.

        The others (uvx, or too old to say) are updated through their client's
        config instead, see UVX_VERSION_FIX. Kept as a list rather than joined
        into a single line: `;` chains commands in bash and PowerShell but not
        in cmd.exe, and a copy button that silently produces a broken command
        line is worse than two lines to paste.
        """
        fixes = getattr(self.server, "client_fixes", None) or {}
        return sorted({fixes[v] for v in drifted if v in fixes} - {UVX_VERSION_FIX})

    def _copy_version_fix(self):
        QgsApplication.clipboard().setText(self.version_fix_btn.property("command"))
        self.version_fix_btn.setText("Copied!")
        QTimer.singleShot(1500, lambda: self.version_fix_btn.setText("Copy fix"))

    def _get_client_info(self, client_name):
        return _client_config_registry(self.repo_dir).get(client_name)

    def _server_url(self, refresh=False):
        """The server archive for a remote (uvx) entry.

        A zip archive instead of a git+ URL: uvx then needs no git executable,
        which is not visible to GUI-spawned MCP servers (e.g. Claude Desktop on
        Windows).
        """
        return server_archive_url(plugin_version(), latest=refresh)

    def _get_server_entry(self, client, remote, refresh=False):
        if remote:
            args = ["--from", self._server_url(refresh), "qgis-mcp-server"]
            if refresh:
                args = ["--refresh-package", "qgis-mcp", *args]
            entry = {
                "command": "uvx",
                "args": args,
            }
        else:
            uv = self._find_uv()
            if uv:
                entry = {
                    "command": uv,
                    "args": [
                        "--directory",
                        str(self.repo_dir),
                        "run",
                        "--no-sync",
                        "src/qgis_mcp/server.py",
                    ],
                }
            else:
                if sys.platform == "win32":
                    python = self.repo_dir / ".venv" / "Scripts" / "python.exe"
                else:
                    python = self.repo_dir / ".venv" / "bin" / "python"
                entry = {
                    "command": str(python),
                    "args": [str(self.repo_dir / "src" / "qgis_mcp" / "server.py")],
                }

        if client == "opencode":
            return {
                "type": "local",
                "command": [entry["command"], *entry["args"]],
            }
        if client == "vscode":
            # VS Code keys its servers by "servers", not "mcpServers", and wants a type.
            return {"type": "stdio", **entry}
        return entry

    def _hermes_preview_text(self, remote: bool, refresh: bool = False) -> str:
        """Return the full setup instructions for Hermes desktop app (Windows).

        Note: the bat-file content here mirrors install.py's _hermes_bat_content().
        The plugin cannot import install.py (it runs inside QGIS), so the logic is
        intentionally duplicated to keep the plugin self-contained.
        """
        home = Path.home()
        appdata = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
        hermes_dir = appdata / "Hermes"
        bat_path = hermes_dir / "qgis-mcp-launch.bat"
        cfg_path = hermes_dir / "config.yaml"

        if remote:
            refresh_flag = "--refresh-package qgis-mcp " if refresh else ""
            launch_cmd = f'uvx {refresh_flag}--from "{self._server_url(refresh)}" qgis-mcp-server'
        else:
            uv = self._find_uv() or "uv"
            launch_cmd = (
                f'"{uv}" --directory "{self.repo_dir}" run --no-sync src/qgis_mcp/server.py'
            )

        bat_lines = [
            "@echo off",
            "REM Launch qgis-mcp-server isolated from Hermes's own Python venv.",
            "REM Clearing venv vars prevents Hermes's pydantic/mcp from being imported.",
            "set VIRTUAL_ENV=",
            "set PYTHONPATH=",
            "set PYTHONHOME=",
            launch_cmd,
        ]
        bat_content = "\n".join(bat_lines)

        bat_escaped = str(bat_path).replace("\\", "\\\\")
        yaml_block = f'mcpServers:\n  qgis:\n    command: "{bat_escaped}"\n    args: []'

        return (
            f"Step 1 - Create this file:\n"
            f"  {bat_path}\n\n"
            f"Contents:\n"
            f"{bat_content}\n\n"
            f"Step 2 - Add to:\n"
            f"  {cfg_path}\n\n"
            f"{yaml_block}\n\n"
            f"See docs/agent-integration.md for full details."
        )

    def update_preview(self):
        client = self.client_combo.currentText()
        remote = self.mode_combo.currentText().startswith("Remote")
        refresh = remote and self.refresh_check.isChecked()
        # Refresh only applies to remote (uvx) mode.
        self.refresh_check.setEnabled(remote)
        info = self._get_client_info(client)
        port = self._port()

        if info.get("entry_format") == "hermes":
            self.preview_label.setText(
                "Manual setup required - copy the .bat content and YAML config below:"
            )
            self.preview_edit.setPlainText(self._hermes_preview_text(remote, refresh))
            return

        if info.get("entry_format") == "claude_cli":
            cli = info.get("cli", "claude")
            # QGIS is a global tool, so Claude Code installs it at user scope.
            # Codex has no scope flag and writes its single config either way.
            scope = " -s user" if cli == "claude" else ""
            if remote:
                refresh_flag = "--refresh-package qgis-mcp " if refresh else ""
                target = f'uvx {refresh_flag}--from "{self._server_url(refresh)}" qgis-mcp-server'
            else:
                uv = self._find_uv() or "uv"
                target = (
                    f'"{uv}" --directory "{self.repo_dir}" run --no-sync src/qgis_mcp/server.py'
                )
            env_flag = "-e" if cli == "claude" else "--env"
            env = "" if port == DEFAULT_PORT else f" {env_flag} QGIS_MCP_PORT={port}"
            cmd = f"{cli} mcp add{scope} qgis{env} -- {target}"
            label = "Run this command in your terminal:"
            if cli == "claude":
                label = (
                    "Run this command in your terminal. If it says qgis already exists, first run "
                    "'claude mcp remove -s user qgis' (this also drops any env settings you "
                    "gave it, such as a token):"
                )
            else:
                label = (
                    "Run this command in your terminal. It replaces a qgis entry you already "
                    "have, with any env settings you gave it, such as a token:"
                )
            self.preview_label.setText(label)
            self.preview_edit.setPlainText(cmd)
            return

        if info.get("entry_format") == "vibe_cli":
            # The same command and args as a JSON client gets, so a checkout
            # without uv falls back to its venv's Python here too.
            entry = self._get_server_entry(client, remote, refresh)
            self.preview_label.setText(
                "Run this command in your terminal, or add the TOML block to "
                "~/.vibe/config.toml ($VIBE_HOME/config.toml if set) yourself "
                "(Vibe Desktop ships no vibe command):"
            )
            self.preview_edit.setPlainText(vibe_preview_text(entry["command"], entry["args"], port))
            return

        # The whole block, as it stands in the file: "qgis" on its own at the top
        # level is not something any client reads. The user's own env values are
        # kept on Apply but not shown, since they can hold a token.
        entry = self._get_server_entry(client, remote, refresh)
        entry = merged_entry(None, entry, port, self._env_key(client))
        key = info.get("key", "servers")
        if "path" in info and info["path"].suffix == ".toml":
            self.preview_edit.setPlainText(toml_edit.block(key, "qgis", entry))
        else:
            self.preview_edit.setPlainText(json.dumps({key: {"qgis": entry}}, indent=2))
        if info.get("print_only"):
            self.preview_label.setText("Add this to .vscode/mcp.json in your project:")
        else:
            self.preview_label.setText(
                f"Apply Config adds this to {info['path']} and keeps your other settings:"
            )

    @staticmethod
    def _env_key(client):
        return "environment" if client == "opencode" else "env"

    def _refresh_versions(self):
        """Show this plugin's version against the MCP servers that connected.

        Set before every early return in refresh_status(): it does not depend on
        which client is selected, and it is the one place a user can see drift
        without asking an agent to run 'diagnose'.
        """
        mine = plugin_version()
        seen = sorted(getattr(self.server, "client_versions", ()) or ())
        if not seen:
            self.version_fix_btn.setVisible(False)
            self.version_label.setText(
                f"Plugin {mine}, MCP server: none connected yet "
                "(start the server and run a tool once)."
            )
            self.version_label.setStyleSheet("color: gray;")
            return
        drifted = [v for v in seen if v != mine]
        fixes = self._version_fix_commands(drifted)
        self.version_fix_btn.setVisible(bool(fixes))
        if drifted:
            self.version_fix_btn.setProperty("command", "\n".join(fixes))
            self.version_fix_btn.setToolTip("Copy to the clipboard:\n" + "\n".join(fixes))
            how = "update your AI client's configuration above"
            if fixes:
                how = "run " + " and ".join(f"`{f}`" for f in fixes) + f" (or {how})"
            self.version_label.setText(
                f"Plugin {mine}, MCP server {', '.join(seen)}. The versions differ. "
                "Everything still works, but tools added since the older half was built "
                f"will be missing. To match them, {how}, then restart your AI client."
            )
            self.version_label.setStyleSheet("color: orange;")
        else:
            self.version_label.setText(
                f"Plugin {mine}, MCP server {', '.join(seen)}. The versions match."
            )
            self.version_label.setStyleSheet("color: green;")

    def _refresh_server_state(self):
        """Show whether the socket server is listening."""
        if self.server is not None:
            self.server_label.setText(f"Server: running on port {self.server.port}")
            self.server_label.setStyleSheet("color: green;")
        else:
            self.server_label.setText("Server: not running")
            self.server_label.setStyleSheet("color: gray;")

    def refresh_status(self):
        self._refresh_server_state()
        self._refresh_versions()
        client = self.client_combo.currentText()
        info = self._get_client_info(client)

        if info.get("entry_format") == "hermes":
            hermes_cfg = info.get("hermes_cfg")
            if hermes_cfg and hermes_cfg.exists():
                self.status_label.setText(
                    f"Status: config.yaml found - verify 'qgis' is in mcpServers ({hermes_cfg})"
                )
                self.status_label.setStyleSheet("color: orange;")
            else:
                cfg_hint = str(hermes_cfg) if hermes_cfg else "%APPDATA%\\Hermes\\config.yaml"
                self.status_label.setText(f"Status: Follow the steps below, then edit {cfg_hint}")
                self.status_label.setStyleSheet("color: gray;")
            self.apply_btn.setEnabled(False)
            self.update_preview()
            return

        if info.get("print_only"):
            self.status_label.setText(info.get("hint", "Then restart the client."))
            self.status_label.setStyleSheet("color: gray;")
            self.apply_btn.setEnabled(False)
            self.update_preview()
            return

        text, color, writable = self._config_status(client, info)
        self.status_label.setText(f"Status: {text}")
        self.status_label.setStyleSheet(f"color: {color};")
        self.apply_btn.setEnabled(writable)
        self.update_preview()

    def _config_status(self, client, info):
        """(text, color, whether Apply may write) for a client's config file."""
        path = info["path"]
        if not path.exists():
            return "Not configured (no config file yet, Apply Config creates it)", "gray", True
        try:
            data, plain = load_config(path)
            entry = config_section(data, info["key"]).get("qgis")
        except (OSError, ValueError) as e:
            return f"Cannot read {path.name}, fix it first: {e}", "red", False

        text, color = "Configured. Restart the client after a change", "green"
        release = pinned_release(entry)
        env_key = self._env_key(client)
        problem = entry_problem(entry, env_key)
        if problem:
            text, color = problem, "orange"
        elif release and release != plugin_version():
            text = f"Configured for server {release}, this plugin is {plugin_version()}"
            color = "orange"
        if not plain:
            text += (
                f". {path.name} has comments, which Apply Config would delete: "
                "add the block above yourself"
            )
        elif color == "orange":
            text += ": click Apply Config"
        # A server reached by url gets its token where it is started.
        by_url = not problem and "command" not in entry
        env = {} if problem else entry.get(env_key) or {}
        if os.environ.get("QGIS_MCP_TOKEN") and not by_url and "QGIS_MCP_TOKEN" not in env:
            text += ". QGIS requires a token: set QGIS_MCP_TOKEN in this entry's env as well"
            color = "orange"
        return text, color, plain

    def run_config(self):
        client = self.client_combo.currentText()
        remote = self.mode_combo.currentText().startswith("Remote")
        refresh = remote and self.refresh_check.isChecked()
        info = self._get_client_info(client)

        if info.get("print_only"):
            return

        path = info["path"]
        key = info["key"]
        entry = self._get_server_entry(client, remote, refresh)

        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            data, plain = load_config(path) if path.exists() else ({}, True)
            if not plain:
                raise ValueError(f"{path.name} has comments, which writing it would delete")

            old = config_section(data, key).get("qgis")
            save_entry(
                path, data, key, merged_entry(old, entry, self._port(), self._env_key(client))
            )

            self.refresh_status()
            QgsMessageLog.logMessage(f"Configured {client} at {path}", "MCP", MSG_INFO)
        except Exception as e:
            QgsMessageLog.logMessage(f"Failed to configure {client}: {e}", "MCP", MSG_CRITICAL)
            self.status_label.setText(f"Status: Failed to write: {e}")
            self.status_label.setStyleSheet("color: red;")
