# Roadmap

What the next releases of QGIS MCP will contain, and when they are expected,
is tracked in **[GitHub milestones](https://github.com/nkarasiak/qgis-mcp/milestones)**:
one milestone per planned version, named after its tag (`v0.16.3`).

Each milestone shows:

- **Due date** - when that version is expected to be released. It is a target,
  not a promise: a release moves when a fix it carries needs more time.
- **Issues and pull requests** - the features and fixes planned for it, open
  and closed, with a progress bar.
- **Description** - what the release is about, in a line or two.

A milestone is closed when its version is tagged. What a published version
actually changed is in its [GitHub release notes](https://github.com/nkarasiak/qgis-mcp/releases)
and in the plugin's changelog (`Plugins` > `Manage and Install Plugins`).

## Versions

Versions follow `MAJOR.MINOR.PATCH`:

- **Patch** (`0.16.3`) - mostly fixes. Released when the fixes in its
  milestone are ready.
- **Minor** (`0.17.0`) - new tools, parameters or settings. A new tool needs
  both halves updated, the QGIS plugin and the MCP server (see
  [Updating](README.md#updating)).

Each release publishes the plugin to the QGIS Plugin Repository and the matching
MCP server as the `vX.Y.Z` tag on GitHub.

## Asking for something

Open an [issue](https://github.com/nkarasiak/qgis-mcp/issues) for a feature or a
bug. Once it is planned for a version, it is added to that version's milestone.
