# QGIS MCP

Connect [QGIS](https://qgis.org/) to any AI agent that speaks the [Model Context Protocol (MCP)](https://modelcontextprotocol.io/), so the agent drives QGIS directly: manage layers, edit features, run processing algorithms, render maps, and more.

127 MCP tools covering layer management, feature editing, processing, rendering, styling, layout & atlas authoring, cross-layer SQL, plugin development, and system management. Compatible with QGIS 3.28–4.x. Model and client agnostic: any MCP client works, among them Claude Code, Codex CLI, Mistral Vibe, Google Antigravity, Gemini CLI, Qwen Code, Kimi Code CLI, GitHub Copilot CLI, opencode, LM Studio, Claude Desktop, Cursor, VS Code, Windsurf, Zed, and more.

## Architecture

```
AI agent ←→ MCP Server (FastMCP) ←→ TCP socket ←→ QGIS Plugin (QTimer) ←→ PyQGIS API
```

1. **QGIS Plugin** (`qgis_mcp_plugin/`) - Runs inside QGIS. Non-blocking TCP socket server that processes JSON commands within QGIS's event loop.
2. **MCP Server** (`src/qgis_mcp/server.py`) - Runs outside QGIS. Exposes QGIS operations as MCP tools via FastMCP, from the official [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk).

## Installation

No clone needed. Requires QGIS 3.28+ and [uv](https://docs.astral.sh/uv/getting-started/installation/).

### 1. Install the QGIS plugin

In QGIS: `Plugins` > `Manage and Install Plugins` > search **QGIS MCP** > Install.

Then click the **QGIS MCP** button in the Plugins toolbar (or `Plugins` > `QGIS MCP` > `Run MCP`). It turns green while the server runs; click it again to stop. The arrow beside it holds the port, **Auto-start on startup** and **Configure…**.

### 2. Connect your coding agent

Easiest: `Plugins` > `QGIS MCP` > `MCP Setup Configurator`, pick your client, then **Apply Config** (or copy what it shows). It uses the MCP server release that matches your plugin.

Or set it up by hand:

<details>
<summary>Claude Code</summary>

```bash
claude mcp add -s user qgis -- uvx --from https://github.com/nkarasiak/qgis-mcp/archive/refs/heads/main.zip qgis-mcp-server
```

Scope reference:

| Flag | Stored in | Visible to |
|------|-----------|-----------|
| `-s local` (default) | `~/.claude.json`, under the project's path | You, this project |
| `-s project` | `.mcp.json` (committed) | Whole team, this project |
| `-s user` | `~/.claude.json` | You, every project |

</details>

<details>
<summary>Codex CLI</summary>

```bash
codex mcp add qgis -- uvx --from https://github.com/nkarasiak/qgis-mcp/archive/refs/heads/main.zip qgis-mcp-server
```

This replaces a `qgis` entry you already have, including its `env`. The configurator's **Apply Config** keeps it.

Or edit `~/.codex/config.toml` directly:

```toml
[mcp_servers.qgis]
command = "uvx"
args = ["--from", "https://github.com/nkarasiak/qgis-mcp/archive/refs/heads/main.zip", "qgis-mcp-server"]
```

</details>

<details>
<summary>Google Antigravity</summary>

Add to `~/.gemini/config/mcp_config.json` (shared by the Antigravity app, IDE extensions, and `agy` CLI):

```json
{
  "mcpServers": {
    "qgis": {
      "command": "uvx",
      "args": ["--from", "https://github.com/nkarasiak/qgis-mcp/archive/refs/heads/main.zip", "qgis-mcp-server"]
    }
  }
}
```

</details>

<details>
<summary>Gemini CLI</summary>

Add to `~/.gemini/settings.json`:

```json
{
  "mcpServers": {
    "qgis": {
      "command": "uvx",
      "args": ["--from", "https://github.com/nkarasiak/qgis-mcp/archive/refs/heads/main.zip", "qgis-mcp-server"]
    }
  }
}
```

Consumer and individual Gemini CLI tiers transitioned to Google Antigravity on June 18, 2026; the `gemini` target is kept for existing, Enterprise, and API-key setups.

</details>

<details>
<summary>Qwen Code</summary>

Same layout as Gemini CLI. Add to `~/.qwen/settings.json`:

```json
{
  "mcpServers": {
    "qgis": {
      "command": "uvx",
      "args": ["--from", "https://github.com/nkarasiak/qgis-mcp/archive/refs/heads/main.zip", "qgis-mcp-server"]
    }
  }
}
```

</details>

<details>
<summary>Kimi Code CLI</summary>

Add to `~/.kimi-code/mcp.json` (or `$KIMI_CODE_HOME/mcp.json`). A `.kimi-code/mcp.json`
in the working directory overrides it for that project.

```json
{
  "mcpServers": {
    "qgis": {
      "command": "uvx",
      "args": ["--from", "https://github.com/nkarasiak/qgis-mcp/archive/refs/heads/main.zip", "qgis-mcp-server"]
    }
  }
}
```

Kimi has no `mcp add` subcommand - edit the JSON or use the `/mcp-config` TUI.

</details>

<details>
<summary>GitHub Copilot CLI</summary>

Add to `~/.copilot/mcp-config.json` (directory overridable via `$COPILOT_HOME`):

```json
{
  "mcpServers": {
    "qgis": {
      "command": "uvx",
      "args": ["--from", "https://github.com/nkarasiak/qgis-mcp/archive/refs/heads/main.zip", "qgis-mcp-server"]
    }
  }
}
```

</details>

<details>
<summary>LM Studio</summary>

Add to `~/.lmstudio/mcp.json` (`%USERPROFILE%\.lmstudio\mcp.json` on Windows):

```json
{
  "mcpServers": {
    "qgis": {
      "command": "uvx",
      "args": ["--from", "https://github.com/nkarasiak/qgis-mcp/archive/refs/heads/main.zip", "qgis-mcp-server"]
    }
  }
}
```

</details>

<details>
<summary>Mistral Vibe</summary>

With the [Vibe CLI](https://github.com/mistralai/mistral-vibe):

```bash
vibe mcp add qgis --transport stdio --command uvx --arg=--from --arg https://github.com/nkarasiak/qgis-mcp/archive/refs/heads/main.zip --arg qgis-mcp-server
```

Or add this to `~/.vibe/config.toml` (`$VIBE_HOME/config.toml` when `VIBE_HOME` is set) - this also works for Vibe Desktop, which ships no `vibe` command:

```toml
[[mcp_servers]]
name = "qgis"
transport = "stdio"
command = "uvx"
args = ["--from", "https://github.com/nkarasiak/qgis-mcp/archive/refs/heads/main.zip", "qgis-mcp-server"]
```

A project-local `.vibe/config.toml` works too. Start a new session after a change, and remove the server with `vibe mcp remove qgis`. When the plugin listens on a port other than 9876, add `--env QGIS_MCP_PORT=<port>` to the command, or `env = { QGIS_MCP_PORT = "<port>" }` to the TOML block.

</details>

<details>
<summary>Hermes desktop app (Windows)</summary>

Hermes stores MCP servers in `config.yaml` under an `mcpServers` block. A standalone `mcp.json` is **ignored**. You also need a small `.bat` launcher - running `uvx` directly inside Hermes causes a venv conflict (`ModuleNotFoundError: No module named 'pydantic_core._pydantic_core'`).

**Step 1 - Create `%APPDATA%\Hermes\qgis-mcp-launch.bat`:**

```batch
@echo off
REM Clears Hermes's venv vars so uvx uses a clean Python environment.
set VIRTUAL_ENV=
set PYTHONPATH=
set PYTHONHOME=
uvx --from "https://github.com/nkarasiak/qgis-mcp/archive/refs/heads/main.zip" qgis-mcp-server
```

**Step 2 - Add to `%APPDATA%\Hermes\config.yaml`:**

```yaml
mcpServers:
  qgis:
    command: "C:\\Users\\<you>\\AppData\\Roaming\\Hermes\\qgis-mcp-launch.bat"
    args: []
```

Replace `<you>` with your Windows username. Restart Hermes, then verify with:
```
Call the QGIS ping tool.
```

> **Tip:** The QGIS plugin's **Setup & Configurator** dialog has a **hermes** entry in the
> client dropdown. Select it and click **Copy** to get the bat file and YAML pre-filled
> with your local paths.

For the full guide see [`docs/agent-integration.md`](docs/agent-integration.md).

</details>

<details>
<summary>opencode</summary>

Add to `opencode.json` at your project root, or to your global opencode config:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "qgis": {
      "type": "local",
      "command": ["uvx", "--from", "https://github.com/nkarasiak/qgis-mcp/archive/refs/heads/main.zip", "qgis-mcp-server"],
      "enabled": true
    }
  }
}
```

</details>

<details>
<summary>VS Code</summary>

Add to `.vscode/mcp.json` in your project. The key is `servers`; VS Code ignores `mcpServers`.

```json
{
  "servers": {
    "qgis": {
      "type": "stdio",
      "command": "uvx",
      "args": ["--from", "https://github.com/nkarasiak/qgis-mcp/archive/refs/heads/main.zip", "qgis-mcp-server"]
    }
  }
}
```

</details>

<details>
<summary>Claude Desktop, Cursor, Windsurf, Zed and other MCP clients</summary>

Add to your client's MCP config file. Zed uses `context_servers` instead of `mcpServers`; other clients may name it differently too.

```json
{
  "mcpServers": {
    "qgis": {
      "command": "uvx",
      "args": ["--from", "https://github.com/nkarasiak/qgis-mcp/archive/refs/heads/main.zip", "qgis-mcp-server"]
    }
  }
}
```

[`docs/agent-integration.md`](docs/agent-integration.md) lists each client's config file, and covers Nous/Hermes-style agents and troubleshooting.

</details>

To check the connection, ask your agent to call the `ping` tool: it returns `{"pong": true}` when the plugin's server is running.

## Usage

1. **Start the server** - In QGIS, click the QGIS MCP toolbar button (or `Plugins` > `QGIS MCP` > `Run MCP`)
2. **Talk to your agent** - The MCP tools appear automatically. Ask the agent to work with your QGIS project.

### Example prompt

```
You have access to QGIS tools. Do the following:
1. Ping to check the connection
2. Create a new project and save it at "/tmp/my_project.qgz"
3. Load the vector layer "world_map.gpkg" that ships with QGIS ("resources/data/world_map.gpkg")
4. Filter "USA" from the field "adm0_a3"
5. Render the map and show me the result
6. Save the project
```

## Updating

The plugin (inside QGIS) and the MCP server (outside QGIS) must stay in sync - a newer server sending a command the older plugin doesn't know will return an error. Run `diagnose` after any update to verify both sides match.

| Component | Remote install | Local install (`git clone`) |
|-----------|---------------|----------------------------|
| **QGIS plugin** | `Plugins` > `Manage and Install Plugins` > Update | `git pull` (the installer links the plugin folder to your clone), then restart QGIS |
| **MCP server** | uvx caches the downloaded archive - force an update with `uvx --refresh-package qgis-mcp --from https://github.com/nkarasiak/qgis-mcp/archive/refs/heads/main.zip qgis-mcp-server`, then restart your MCP client | `git pull` then restart the MCP server process |

To auto-update instead, add `--refresh-package qgis-mcp` before `--from` in the configs above: uvx then re-resolves this package from GitHub on every launch. **Warning:** this requires network at launch - the MCP server fails to start when offline - and adds ~1–3s to startup. The plain configs above use the cached version and work offline.

The plugin's **Setup & Configurator** writes a different archive: the release tag matching the plugin (`.../archive/refs/tags/v<version>.zip`), so **Apply Config** installs the server that goes with the plugin you have. After updating the plugin, click Apply again to move the server to the new release. Its **Always pull latest server from GitHub** box writes the `main` archive with `--refresh-package` instead.

The Plugin Manager reloads the plugin when it updates it, which stops the server: if the toolbar button is no longer green, click it. Stopping and starting the server does not load new code by itself.

## Tools (127)

| Category | Tools |
|----------|-------|
| **Project** | `load_project`, `create_new_project`, `save_project`, `get_project_info`, `set_project_crs` |
| **Layers** | `get_layers`, `add_vector_layer`, `add_raster_layer`, `add_web_layer`, `remove_layer`, `find_layer`, `create_memory_layer`, `set_layer_visibility`, `zoom_to_layer`, `get_layer_extent`, `set_layer_property`, `get_layer_crs`, `set_layer_crs`, `get_active_layer`, `set_active_layer`, `add_table_join`, `export_layer` |
| **Features** | `get_layer_features`, `add_features`, `update_features`, `update_feature_geometry`, `delete_features`, `select_features`, `get_selection`, `clear_selection`, `get_field_statistics`, `get_unique_values` |
| **Fields** | `add_field`, `delete_field`, `rename_field`, `field_calculator` |
| **Editing** | `start_editing`, `commit_edits`, `rollback_edits`, `get_edit_status`, `undo_edits`, `redo_edits` |
| **Styling** | `set_layer_style` (single, categorized, graduated), `set_raster_style` (pseudocolor, gray, RGB, hillshade), `apply_style_qml`, `save_style_qml`, `get_layer_labeling`, `set_layer_labeling`, `get_label_diagnostics` |
| **Connections** | `list_connections`, `create_postgresql_connection`, `list_connection_tables`, `add_layer_from_connection`, `import_layer_to_connection`, `execute_connection_sql` |
| **Rendering** | `render_map`, `get_canvas_screenshot`, `get_3d_screenshot`, `get_canvas_extent`, `set_canvas_extent`, `get_canvas_scale`, `set_canvas_scale` |
| **Bookmarks & themes** | `add_bookmark`, `get_bookmarks`, `remove_bookmark`, `add_map_theme`, `get_map_themes`, `apply_map_theme`, `remove_map_theme` |
| **Processing** | `execute_processing`, `execute_processing_batch`, `list_processing_algorithms`, `get_algorithm_help`, `get_processing_providers`, `create_processing_model`, `list_processing_models`, `run_model`, `start_processing_job`, `get_processing_job`, `cancel_processing_job` |
| **Session** | `create_checkpoint`, `list_checkpoints`, `restore_checkpoint`, `export_session` |
| **Analysis** | `raster_calculator`, `zonal_statistics`, `sample_raster_values`, `spatial_join` |
| **Layouts** | `list_layouts`, `export_layout`, `create_layout`, `create_cartography_layout`, `add_layout_map`, `add_layout_label`, `add_layout_legend`, `add_layout_scalebar`, `add_layout_picture`, `add_layout_table`, `get_layout_info`, `remove_layout` |
| **Atlas** | `configure_atlas`, `export_atlas` |
| **Query** | `execute_sql`, `evaluate_expression`, `identify_features` |
| **Layer tree** | `get_layer_tree`, `create_layer_group`, `move_layer_to_group`, `duplicate_layer`, `set_layer_order` |
| **Plugins** | `list_plugins`, `get_plugin_info`, `reload_plugin` |
| **System** | `ping`, `diagnose`, `list_qgis_instances`, `get_qgis_info`, `get_raster_info`, `get_message_log`, `execute_code`, `batch_commands`, `validate_expression`, `get_project_variables`, `set_project_variable`, `get_setting`, `set_setting`, `transform_coordinates` |

All tools are async with human-readable titles. Read-only, destructive and idempotent tools carry the matching MCP annotation. Destructive tools rely on your client's own confirmation gate, which reads the `destructive` annotation; set `QGIS_MCP_AUTO_CONFIRM=0` to have the server elicit a second confirmation as well (this needs a client that supports MCP elicitation). Long-running tools report progress via MCP logging.

For `execute_processing`, `execute_processing_batch` and `start_processing_job`, use the exact parameter names from `get_algorithm_help` (for example, `DISTANCE` for `native:buffer`). An unknown name fails that run and the error lists the accepted names.

### Compound tool mode

Set `QGIS_MCP_TOOL_MODE=compound` to reduce the granular tools to 27 grouped tools (every granular command stays reachable), cutting schema overhead per LLM turn. Each compound tool takes an `action` parameter plus a `params` object holding that action's parameters:

```bash
QGIS_MCP_TOOL_MODE=compound uv run --no-sync src/qgis_mcp/server.py
```

```json
{ "action": "load", "params": { "path": "/data/city.qgz" } }
```

Omit `params` for actions that take none (`{"action": "ping"}`).

Groups: `system`, `project`, `layer`, `features`, `selection`, `style`, `canvas`, `render`, `processing`, `code`, `batch`, `layer_tree`, `plugins`, `variables`, `settings`, `expression`, `query`, `transform`, `message_log`, `layer_property`, `field`, `analysis`, `bookmarks`, `map_themes`, `active_layer`, `editing`, `connection`.

## Configuration

| Environment variable | Default | Description |
|---------------------|---------|-------------|
| `QGIS_MCP_HOST` | `localhost` | Host for socket connection |
| `QGIS_MCP_PORT` | `9876` | Port for socket connection. The QGIS plugin reads it too: set in the environment QGIS is launched from, it overrides the port saved in the plugin's dropdown for that window. |
| `QGIS_MCP_INSTANCES` | _(unset)_ | Address several running QGIS windows from one server. See [Multiple QGIS instances](#multiple-qgis-instances). |
| `QGIS_MCP_TOKEN` | _(unset)_ | Optional shared secret. When set, the plugin rejects any command without a matching token. See [Authentication](#authentication). |
| `QGIS_MCP_TRANSPORT` | `stdio` | MCP transport: `stdio` or `streamable-http` |
| `QGIS_MCP_HTTP_TOKEN` | _(unset)_ | Bearer token clients of the `streamable-http` endpoint must send. See [Authentication](#authentication). |
| `QGIS_MCP_LOG_FILE` | `~/.local/share/qgis-mcp/server.log` | Log file path (empty to disable) |
| `QGIS_MCP_LOG_LEVEL` | `INFO` | File log level |
| `QGIS_MCP_TOOL_MODE` | `granular` | `granular` (127 tools) or `compound` (27 grouped) |
| `QGIS_MCP_AUTO_CONFIRM` | on | Confirmation elicitation on destructive tools (`execute_code`, `remove_layer`, `delete_features`, `update_features`, `field_calculator`, `load_project`, ...) is skipped by default: your client already asks before running them, so it was a second prompt for the same call. Set to `0`/`false`/`no`/`off` to elicit anyway - worth it only for a client that runs tools unattended. The client must support MCP elicitation: if it does not, or its prompt fails, these tools refuse to run. They are also refused inside `batch_commands` while this is off. |
| `QGIS_MCP_MODE` | _(unset)_ | `restricted` allows only read-only commands. See [Restricted mode](#restricted-mode). |
| `QGIS_MCP_ALLOW`, `QGIS_MCP_DENY` | _(unset)_ | Commands to add to or remove from what restricted mode allows. |
| `QGIS_MCP_REQUIRE_TOKEN` | _(unset)_ | `1`/`true`/`yes`/`on`: refuse to start without `QGIS_MCP_TOKEN`, even on `localhost`. Set it for QGIS and for the MCP server. |
| `QGIS_MCP_MAX_ROWS` | _(unset)_ | Set in QGIS's environment: the most rows one call may return (`get_layer_features`, `get_unique_values`, `identify_features`, `execute_sql`, `execute_connection_sql`). A larger `limit`, or `-1`, is refused rather than trimmed; a call that does not say gets the cap. |
| `QGIS_MCP_MAX_IMAGE_SIDE` | _(unset)_ | Set in QGIS's environment: the largest `width` or `height` `render_map` may return, in pixels. Same rule: larger is refused, unspecified gets the cap. |
| `QGIS_MCP_AUDIT_LOG` | _(unset)_ | Set in QGIS's environment to a file path: the plugin appends one JSON line per command (time, command name, outcome, duration in ms), including calls from other socket clients and each command inside a batch. No parameters or results, so the file holds no project data; a name that is not a plugin command is recorded as `<unknown>`, so a client cannot write its own text there either. Rotated past 5 MB, keeping the last five files (`<path>.1` is the newest). |

### Authentication

By default the socket has **no authentication** - it binds to `localhost` only, but any process on the machine that can reach the port can drive QGIS (including `execute_code`, which runs arbitrary PyQGIS). For shared or multi-user machines, set a shared secret so only callers that know it can connect:

1. Set `QGIS_MCP_TOKEN` in the **environment QGIS runs in** (so the plugin enforces it), then start QGIS and the server. The QGIS log shows `Token authentication ENABLED`.
2. Set the **same** value in the MCP server's environment - add it to the `env` block of your MCP client config:

   ```json
   {
     "mcpServers": {
       "qgis": {
         "command": "uvx",
         "args": ["--from", "https://github.com/nkarasiak/qgis-mcp/archive/refs/heads/main.zip", "qgis-mcp-server"],
         "env": { "QGIS_MCP_TOKEN": "your-long-random-secret" }
       }
     }
   }
   ```

The token is compared in constant time. When `QGIS_MCP_TOKEN` is unset (the default), behaviour is unchanged. This raises the bar against other local users/processes; a process running as the same user can still read the token from your config, so it is not a sandbox.

One exception: binding the plugin to a **non-loopback address** requires a token. Exposing arbitrary PyQGIS execution to the network without authentication is not a state you should be able to reach by accident, so the plugin refuses to start on such an address until `QGIS_MCP_TOKEN` is set (in QGIS and in the MCP server).

With `QGIS_MCP_TRANSPORT=streamable-http`, anyone who can reach the HTTP endpoint can drive QGIS too. Set `QGIS_MCP_HTTP_TOKEN` so that it only answers requests carrying `Authorization: Bearer <token>`. When a socket token is set or required, the server does not start without it.

### Restricted mode

To let an agent look but not change anything, set `QGIS_MCP_MODE=restricted` **both** where QGIS is launched (the plugin enforces it) and in the MCP server's `env` block (it hides the refused tools). It needs `QGIS_MCP_TOKEN` in both places as well.

- `QGIS_MCP_ALLOW` adds commands to the read-only set and `QGIS_MCP_DENY` removes them, as comma-separated names (e.g. `QGIS_MCP_ALLOW=add_vector_layer,zoom_to_layer`). Set the same lists in both places too: a command allowed in only one of them stays refused.
- They take command names, which are the tool names except for two: `render_map` is `render_map_base64` and `batch_commands` is `batch`.
- `QGIS_MCP_ALLOW=*` allows every command, so `QGIS_MCP_DENY` alone says what is refused. It works by command name: other commands with a similar effect stay allowed, `execute_code` above all, which can do anything.
- Not supported with `QGIS_MCP_TOOL_MODE=compound`.

### Multiple QGIS instances

One server registration can drive several running QGIS windows. Start each QGIS with the plugin on its own port, then list them in `QGIS_MCP_INSTANCES` as comma-separated `name=port` or `name=host:port` entries.

Set a window's port in the dropdown next to the MCP toolbar button (the arrow beside the logo) before starting the server. That choice is saved per QGIS profile, so two windows on the same profile would both start on it; launch each with its own `QGIS_MCP_PORT` instead (for example `QGIS_MCP_PORT=9877 qgis`), which overrides the saved port without changing it. The same applies when another program already listens on 9876 (Blender's MCP add-on does by default).

```json
{
  "mcpServers": {
    "qgis": {
      "command": "uvx",
      "args": ["--from", "https://github.com/nkarasiak/qgis-mcp/archive/refs/heads/main.zip", "qgis-mcp-server"],
      "env": { "QGIS_MCP_INSTANCES": "default=9876,planning=9877,archive=lab-box:9878" }
    }
  }
}
```

- Every tool takes an optional `instance` argument (`get_layers(instance="planning")`). Omitting it targets the entry named `default`, or - when no entry is called `default` - the **first** entry listed, so `planning=9877,archive=9878` works without renaming anything.
- `list_qgis_instances` returns the configured names with their host, port, and current reachability. An unknown name is rejected with the list of valid names.
- Instance names match `[A-Za-z0-9_-]+`; entries without a host use `QGIS_MCP_HOST` (default `localhost`).
- Each instance has its own pooled connection and its own lock, so two QGIS windows can be driven concurrently.
- **Not supported with `QGIS_MCP_TOOL_MODE=compound`.** Compound tools carry no `instance` argument, so every call would silently hit one instance; configuring more than one instance in compound mode refuses to start rather than routing writes to the wrong QGIS.
- When `QGIS_MCP_INSTANCES` is unset, exactly one instance named `default` is defined from `QGIS_MCP_HOST`/`QGIS_MCP_PORT` - existing setups are unaffected.
- `QGIS_MCP_TOKEN` is shared across instances: the same secret must be set in every QGIS.

## Contributing

```bash
git clone https://github.com/nkarasiak/qgis-mcp.git
cd qgis-mcp
python install.py   # symlinks plugin + configures your MCP client
```

`install.py` options: `--clients claude-desktop,cursor`, `--remote` (uvx instead of uv run), `--profile myprofile`, `--uninstall`.

Known client names: `claude-desktop`, `cursor`, `vscode`, `windsurf`, `zed`, `claude-code`, `codex`, `opencode`, `hermes`, `kimi`, `antigravity`, `gemini`, `qwen`, `copilot-cli`, `lmstudio`, `vibe` (`hermes` on Windows only).

> **Windows (Microsoft Store / MSIX Claude Desktop):** `install.py` uses `--directory` instead of `cwd` in generated configs. This is required for Store-installed Claude Desktop, which runs MCP servers in an MSIX sandbox that silently drops `cwd`. If you configure manually, use `uv --directory "/path/to/qgis-mcp" run --no-sync src/qgis_mcp/server.py` - this works on both MSIX and standalone installs. You can identify a Store install when the config file is under `%LOCALAPPDATA%\Packages\Claude_<id>\LocalCache\Roaming\Claude\` instead of `%APPDATA%\Claude\`.

```bash
# Unit tests (no QGIS needed - mocked socket)
uv run --no-sync pytest tests/ --ignore=tests/test_qgis_live.py --ignore=tests/test_live_silent_failures.py --ignore=tests/test_stress.py --ignore=tests/test_tdd.py -v

# Integration tests (requires QGIS plugin running). They replace the open project
# without asking to save it, so use a separate QGIS window with nothing in it.
uv run --no-sync pytest tests/test_qgis_live.py tests/test_live_silent_failures.py tests/test_stress.py tests/test_tdd.py -v
```

## Contributors

Thanks to everyone who has contributed code, fixes and ideas to QGIS MCP:

- [Nicolas Karasiak](https://github.com/nkarasiak) (@nkarasiak)
- [Konstantinos Pantelios](https://github.com/pancost) (@pancost)
- [Gunther Schulz](https://github.com/Gunther-Schulz) (@Gunther-Schulz)
- [Víctor Olaya](https://github.com/volaya) (@volaya)
- [Michel Hua](https://github.com/mycaule) (@mycaule)
- [Adrien Claudington](https://github.com/Sir-Adrien-Claudington) (@Sir-Adrien-Claudington)
- [@christian-specter](https://github.com/christian-specter)
- [Aaron Wheeler](https://github.com/awheeler262) (@awheeler262)
- [Bruno Allyf](https://github.com/GeoTractatio) (@GeoTractatio)
- [@nakamori1024](https://github.com/nakamori1024)
- [@abdelaalimouid](https://github.com/abdelaalimouid)
- [Matt Van Horn](https://github.com/mvanhorn) (@mvanhorn)
- [@Ahmad-Akram7](https://github.com/Ahmad-Akram7)

See the [full list on GitHub](https://github.com/nkarasiak/qgis-mcp/graphs/contributors). Your name belongs here too: see [CONTRIBUTING.md](CONTRIBUTING.md).

## License

This project is dual-licensed. Each component is distributed under its own license:

- **QGIS Plugin** (`qgis_mcp_plugin/`) - [GNU GPL v2 or later](qgis_mcp_plugin/LICENSE)
- **MCP Server** (`src/qgis_mcp/`) - [MIT](src/qgis_mcp/LICENSE)
