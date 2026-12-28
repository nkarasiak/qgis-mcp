"""Change one table of a TOML file, and leave the rest of the text as it is.

Codex keeps its MCP servers in config.toml, next to comments and settings of the
user's own. The standard library reads TOML but does not write it, so only the
lines that change are edited, and the result is read back: when it is not
exactly the old content plus the change, it is refused rather than written.
"""

import copy
import json
import re

try:
    import tomllib
except ImportError:  # Python < 3.11, as in some QGIS 3 installs
    tomllib = None


def loads(text):
    """*text* as a dict. A ValueError says why it is not TOML."""
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"not valid TOML: {error}") from None


def _value(value):
    """A string, a list or a dict of strings as a TOML value."""
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{_key(k)} = {_value(v)}" for k, v in value.items()) + " }"
    if isinstance(value, list):
        return "[" + ", ".join(_value(v) for v in value) + "]"
    return json.dumps(value, ensure_ascii=False)


def _key(key):
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else json.dumps(key, ensure_ascii=False)


def _name_pattern(name):
    return rf"(?:{re.escape(name)}|\"{re.escape(name)}\"|'{re.escape(name)}')"


def _complete(lines):
    """True when *lines* are TOML by themselves, not cut inside a value."""
    try:
        loads("\n".join(lines) + "\n")
    except ValueError:
        return False
    return True


def _table(lines, *names):
    """(index of the table's header, index after its last line), or None."""
    dotted = r"\s*\.\s*".join(_name_pattern(n) for n in names)
    header = re.compile(rf"\s*\[\s*{dotted}\s*\]\s*(#.*)?$")
    for start, line in enumerate(lines):
        if header.match(line) and _complete(lines[:start]):
            for end in range(start + 1, len(lines)):
                # A value of several lines can have lines that start with "[" too.
                if re.match(r"\s*\[", lines[end]) and _complete(lines[start:end]):
                    return start, end
            return start, len(lines)
    return None


def _set_key(lines, table, key, value, eol):
    """Give *key* of *table* the *value*, or take it out when *value* is None."""
    start, end = table
    place = i = start + 1
    while i < end:
        after = i + 1
        while after < end and not _complete(lines[i:after]):  # a list on several lines
            after += 1
        if re.match(rf"\s*{_name_pattern(key)}\s*[=.]", lines[i]):  # or "key.a = ..."
            del lines[i:after]
            end -= after - i
            place = i
        else:
            i = after
    if value is not None:
        lines.insert(place, f"{_key(key)} = {_value(value)}{eol}")


def block(key, name, entry):
    """*entry* as the text of the table ``[key.name]``."""
    plain = {k: v for k, v in entry.items() if not isinstance(v, dict)}
    text = [f"[{_key(key)}.{_key(name)}]", *(f"{_key(k)} = {_value(v)}" for k, v in plain.items())]
    for k, table in entry.items():
        if isinstance(table, dict):
            text += ["", f"[{_key(key)}.{_key(name)}.{_key(k)}]"]
            text += [f"{_key(n)} = {_value(v)}" for n, v in table.items()]
    return "\n".join(text)


def with_entry(text, key, name, entry):
    """*text* with the table ``[key.name]`` holding *entry*, everything else untouched."""
    data = loads(text)
    expected = copy.deepcopy(data)
    expected.setdefault(key, {})[name] = entry
    lines = text.split("\n")  # a "\r" stays at the end of its line
    eol = "\r" if "\r\n" in text else ""

    old = data.get(key, {}).get(name)
    if old is None:
        new = block(key, name, entry).split("\n")
        if lines[-1]:  # the last line has no line end yet
            lines[-1] += eol
        else:
            lines.pop()
        if lines and lines[-1].strip():
            new.insert(0, "")
        lines += [*(line + eol for line in new), ""]
    elif isinstance(old, dict) and _table(lines, key, name):
        for k in [*(k for k in old if k not in entry), *entry]:
            before, after = old.get(k), entry.get(k)
            if before == after:
                continue
            sub = _table(lines, key, name, k)
            if sub and after is None:
                kept = [line for line in lines[slice(*sub)] if re.match(r"\s*(#|$)", line)]
                lines[slice(*sub)] = kept
            elif sub and isinstance(before, dict) and isinstance(after, dict):
                for n in [*(n for n in before if n not in after), *after]:
                    if before.get(n) != after.get(n):
                        _set_key(lines, _table(lines, key, name, k), n, after.get(n), eol)
            else:
                _set_key(lines, _table(lines, key, name), k, after, eol)

    result = "\n".join(lines)
    try:
        done = loads(result) == expected
    except ValueError:
        done = False
    if not done:
        raise ValueError(f"its '{name}' entry is written in a way that cannot be changed safely")
    return result
