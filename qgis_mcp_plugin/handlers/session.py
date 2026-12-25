"""Handlers for the session: project checkpoints, and the journal as a script."""

import contextlib
import os
import secrets
import tempfile
import time
from typing import ClassVar

from qgis.core import QgsFeatureRequest, QgsMessageLog, QgsProject

from ..compat import LAYER_VECTOR, MSG_INFO
from ..constants import PLUGIN_PACKAGE
from ..errors import CommandError
from ..registry import command

# Runs in the QGIS Python console. Each call goes through the plugin's own
# dispatch, so a replay gets the same validation and output checks as the
# session it came from.
_SCRIPT_HEADER = '''\
"""Replay of a QGIS MCP session, exported {created}.

Run it from the QGIS Python console (Plugins > Python Console > Show Editor,
open, Run) with the QGIS MCP plugin loaded and its server started. It stops at
the first command that fails.
"""

from qgis.core import QgsProject
from qgis.utils import plugins

_server = plugins["{plugin}"].server
if _server is None:
    raise RuntimeError("Start the QGIS MCP server first (Plugins > QGIS MCP)")

# Layer ids and layout item uuids differ on every run: the one each had when the
# session was recorded, mapped onto the one it has in this run.
_ids = {{}}


def _swap(value):
    if isinstance(value, str):
        return _ids.get(value, value)
    if isinstance(value, list):
        return [_swap(v) for v in value]
    if isinstance(value, dict):
        return {{k: _swap(v) for k, v in value.items()}}
    return value


def mcp(command, _creates=(), _items=(), **params):
    project = QgsProject.instance()
    before = set(project.mapLayers())
    response = _server._dispatch({{"type": command, "params": _swap(params)}})
    if response["status"] != "success":
        raise RuntimeError(f"{{command}}: {{response['message']}}")
    result = response["result"]
    if isinstance(result, dict) and result.get("executed") is False:
        raise RuntimeError(f"{{command}}: {{result.get('traceback') or result.get('error')}}")
    added = [project.mapLayer(i) for i in project.mapLayers() if i not in before]
    for old_id, name in _creates:
        match = next((lyr for lyr in added if lyr.name() == name), None)
        match = match or (added[0] if added else None)
        if match is not None:
            _ids[old_id] = match.id()
            added.remove(match)
    if _items:
        _ids.update(zip(_items, _server._item_uuids(result)))
    return result

'''


def _fits_raw_block(value):
    """Whether *value* reads back exactly from an r'''...''' block."""
    if not isinstance(value, str) or "\n" not in value or "'''" in value:
        return False
    if value[-1] in "\\'":
        return False
    return all(c in "\n\t" or c.isprintable() for c in value)


def _literal(value):
    """*value* as Python source; multi-line text as a raw block, as it was written.

    Only printable text goes in the raw block: a NUL there makes the whole
    script fail to compile, a carriage return is rewritten by the file's
    newline handling, and a lone surrogate cannot be written as UTF-8 at all.
    repr() escapes each of them.
    """
    if _fits_raw_block(value):
        return f"r'''{value}'''"
    return repr(value)


def _replay_line(entry):
    args = [repr(entry["command"])]
    args += [f"{name}={_literal(value)}" for name, value in entry["params"].items()]
    if entry["creates"]:
        args.append(f"_creates={entry['creates']!r}")
    if entry["items"]:
        args.append(f"_items={entry['items']!r}")
    return f"mcp({', '.join(args)})"


class SessionHandlers:
    """Checkpoints of the project, and the session journal exported as a script."""

    # Checkpoints kept; creating one more deletes the oldest.
    _MAX_CHECKPOINTS: ClassVar[int] = 20

    @staticmethod
    def _item_uuids(result):
        """The uuids of the layout items a command made, in a fixed order."""
        if not isinstance(result, dict):
            return []
        items = result.get("items")
        uuids = list(items.values()) if isinstance(items, dict) else [result.get("uuid")]
        return [uuid for uuid in uuids if isinstance(uuid, str)]

    @command
    def create_checkpoint(self, name=None, **kwargs):
        """Snapshot the project so restore_checkpoint can return to it.

        The project is written to a temporary .qgz, which holds everything a
        project file does: layers, styles, labels, layouts, themes, variables.
        Memory layers keep no features in a project file, so a copy of each is
        taken alongside. Data in files and databases is not copied, and edits
        not yet committed are in neither.
        """
        project = QgsProject.instance()
        # The counter restarts with the server, so an id a client still holds from
        # before must not name a newer checkpoint: the random part keeps it unknown.
        checkpoint_id = f"cp{next(self._checkpoint_ids)}-{secrets.token_hex(4)}"
        if self._checkpoint_dir is None:
            self._checkpoint_dir = tempfile.mkdtemp(prefix="qgis-mcp-checkpoints-")
        path = os.path.join(self._checkpoint_dir, f"{checkpoint_id}.qgz")

        vectors = [lyr for lyr in project.mapLayers().values() if lyr.type() == LAYER_VECTOR]
        memory = {
            lyr.id(): self._materialize_unfiltered(lyr)
            for lyr in vectors
            if lyr.providerType() == "memory"
        }
        uncommitted = [
            lyr.name()
            for lyr in vectors
            if lyr.providerType() != "memory" and lyr.isEditable() and lyr.isModified()
        ]
        file_name, dirty = project.fileName(), project.isDirty()
        try:
            written = project.write(path)
        finally:
            # write(path) makes the temp file the project's own; the user's
            # project must stay where it was, saved or not.
            project.setFileName(file_name)
            project.setDirty(dirty)
        if not written:
            error = project.error()
            raise CommandError(f"Could not write the checkpoint{f': {error}' if error else ''}")

        checkpoint = {
            "id": checkpoint_id,
            "name": name or checkpoint_id,
            "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "layer_count": len(project.mapLayers()),
            "path": path,
            "memory": memory,
            # A memory layer's filter is not kept by the project file either.
            "memory_filters": {
                lyr.id(): lyr.subsetString()
                for lyr in vectors
                if lyr.providerType() == "memory" and lyr.subsetString()
            },
            # The journal as it stands: a restore puts it back, so restoring an
            # older checkpoint and then this one does not lose what led here.
            "journal": list(self._journal),
            "journal_truncated": self._journal_truncated,
        }
        self._checkpoints[checkpoint_id] = checkpoint
        while len(self._checkpoints) > self._MAX_CHECKPOINTS:
            oldest = self._checkpoints.pop(next(iter(self._checkpoints)))
            with contextlib.suppress(OSError):
                os.remove(oldest["path"])
        QgsMessageLog.logMessage(f"Checkpoint {checkpoint_id} created", self.LOG_TAG, MSG_INFO)

        response = self._checkpoint_summary(checkpoint)
        if uncommitted:
            response["uncommitted_edits"] = uncommitted
            response["note"] = (
                "These layers have edits not yet committed, which the checkpoint does "
                "not hold. Commit them first to include them."
            )
        return response

    @staticmethod
    def _materialize_unfiltered(layer):
        """Every feature of *layer*, including those its filter hides.

        The memory layer comes back empty from the project file, so a feature
        left out of the copy is gone after a restore.
        """
        subset = layer.subsetString()
        if not subset:
            return layer.materialize(QgsFeatureRequest())
        # QGIS refuses to change a filter while an edit session is open, and the
        # memory provider applies the filter itself, so there is no unfiltered
        # read to fall back on. Copying the filtered features would lose the
        # rest for good on restore (the layer is truncated, then refilled), so
        # refuse - nothing has been written yet.
        if not layer.setSubsetString(""):
            raise CommandError(
                f"Cannot checkpoint memory layer {layer.name()!r}: its filter hides "
                "features and QGIS will not lift it while the layer is being edited. "
                "Commit or roll back its edits (or clear its filter), then try again."
            )
        try:
            return layer.materialize(QgsFeatureRequest())
        finally:
            layer.setSubsetString(subset)

    @staticmethod
    def _checkpoint_summary(checkpoint):
        return {key: checkpoint[key] for key in ("id", "name", "created", "layer_count")}

    @command
    def list_checkpoints(self, **kwargs):
        checkpoints = [self._checkpoint_summary(cp) for cp in self._checkpoints.values()]
        return {"checkpoints": checkpoints, "count": len(checkpoints)}

    @command
    def restore_checkpoint(self, checkpoint_id, **kwargs):
        """Put the project back as it was at *checkpoint_id*.

        Everything the project holds is replaced, uncommitted edits included.
        The project keeps its own file name, and stays unsaved until the user
        saves it. The journal is rewound too, so export_session replays the
        restored state rather than the steps that were undone.
        """
        checkpoint = self._checkpoints.get(checkpoint_id)
        if checkpoint is None:
            known = ", ".join(self._checkpoints) or "none"
            raise CommandError(f"No checkpoint {checkpoint_id!r}. Known checkpoints: {known}")
        self._refuse_while_jobs_run("restore a checkpoint")
        project = QgsProject.instance()
        file_name = project.fileName()
        ok, unavailable = self._read_project(checkpoint["path"])
        if not ok:
            error = project.error()
            # A failed read() still adopts the checkpoint as the project's file.
            project.setFileName(file_name)
            raise CommandError(f"Could not read the checkpoint{f': {error}' if error else ''}")
        project.setFileName(file_name)
        for layer_id, snapshot in checkpoint["memory"].items():
            layer = project.mapLayer(layer_id)
            if layer is None:
                continue
            provider = layer.dataProvider()
            provider.truncate()
            provider.addFeatures(list(snapshot.getFeatures()))
            subset = checkpoint.get("memory_filters", {}).get(layer_id)
            if subset:
                layer.setSubsetString(subset)
            layer.updateExtents()
        project.setDirty(True)
        self._refresh_canvas()
        self._journal.clear()
        self._journal.extend(checkpoint["journal"])
        self._journal_truncated = checkpoint["journal_truncated"]
        QgsMessageLog.logMessage(f"Checkpoint {checkpoint_id} restored", self.LOG_TAG, MSG_INFO)
        response = {"restored": checkpoint_id, **self._checkpoint_summary(checkpoint)}
        if unavailable:
            # Their sources went missing after the checkpoint (or before it).
            response["unavailable_layers"] = unavailable
        return response

    @command
    def export_session(self, path=None, clear=False, **kwargs):
        """The commands that changed something this session, as a PyQGIS script.

        Returns the script, or writes it to *path* and returns only the path.
        Every client connected to this QGIS shares one journal.
        """
        entries = list(self._journal)
        script = _SCRIPT_HEADER.format(
            created=time.strftime("%Y-%m-%d %H:%M"), plugin=PLUGIN_PACKAGE
        )
        script += "".join(f"{_replay_line(entry)}\n" for entry in entries)
        response = {"command_count": len(entries)}
        if self._journal_truncated:
            response["truncated"] = True
            response["note"] = (
                f"The oldest commands were dropped: only {self.MAX_JOURNAL} are kept."
            )
        if path:
            try:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(script)
            except OSError as e:
                raise CommandError(f"Cannot write {path}: {e.strerror}") from e
            response["path"] = path
        else:
            response["script"] = script
        if clear:
            self._journal.clear()
            self._journal_truncated = False
            # Exported is exported: a later restore must not bring it back.
            for checkpoint in self._checkpoints.values():
                checkpoint["journal"] = []
                checkpoint["journal_truncated"] = False
        return response
