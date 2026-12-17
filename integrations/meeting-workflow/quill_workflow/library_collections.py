"""Local organization is independent of capture paths, filing, and sharing."""
import os
import re
import secrets
import stat
import unicodedata

from .local_deletion import _lock
from .pipeline import WorkflowError, atomic_json, read_json

_KEY = re.compile(r"[0-9a-f]{24}")


class Conflict(WorkflowError):
    pass


def _require(ok):
    if not ok:
        raise ValueError("Invalid collection change")


def _name(value):
    _require(isinstance(value, str) and 0 < len(value.strip()) <= 80
             and not any(unicodedata.category(c).startswith("C") for c in value))
    return value.strip()


def read(state):
    path = state / "library-collections-v1.json"
    if not os.path.lexists(path):
        return dict(revision="initial", folders=[], assignments={})
    info = path.lstat()
    _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
             and not info.st_mode & 0o077)
    data = read_json(path, 2_000_000)
    _require(set(data) == {"revision", "folders", "assignments"} and _KEY.fullmatch(data["revision"]))
    _validate(data)
    return data


def _validate(data):
    folders = data["folders"]
    _require(isinstance(folders, list) and len(folders) <= 500)
    parents, names = {}, set()
    for folder in folders:
        _require(set(folder) == {"id", "name", "parent"})
        identity, parent = folder["id"], folder["parent"]
        _require(_KEY.fullmatch(identity) and identity not in parents)
        label = (parent, _name(folder["name"]).casefold())
        _require(label not in names)
        names.add(label)
        parents[identity] = parent
    for identity in parents:
        seen = set()
        while identity is not None:
            _require(identity in parents and identity not in seen and len(seen) < 10)
            seen.add(identity)
            identity = parents[identity]
    moves = data["assignments"]
    _require(isinstance(moves, dict) and len(moves) <= 20_000)
    _require(all(_KEY.fullmatch(job) and target in parents for job, target in moves.items()))


def visible(data, local):
    return dict(data, assignments={key: f for key, f in data["assignments"].items() if key in local})


def snapshot(state, local):
    try:
        return visible(read(state), local)
    except (KeyError, TypeError, ValueError, OSError, WorkflowError, RecursionError):
        # Preserve the original file and never hand out a writable revision
        # after a bad read. This optional organization layer cannot block Recent.
        return dict(revision=None, unavailable=True, folders=[], assignments={})


def change(state, request, local):
    with _lock(state / "library-collections-v1.lock"):
        data = read(state)
        if request.get("revision") != data["revision"]:
            raise Conflict("Collections changed. Refresh the Library.")
        folders, moves = data["folders"], data["assignments"]
        known = {f["id"]: f for f in folders}
        op, target = request.get("op"), request.get("target")
        _require(target is None or target in known)
        if op == "new":
            folders.append(dict(id=secrets.token_hex(12), name=_name(request["name"]), parent=target))
        elif op == "rename":
            known[target]["name"] = _name(request["name"])
        elif op == "remove":
            _require(target is not None and not any(f["parent"] == target for f in folders))
            folders.remove(known[target])
            data["assignments"] = {k: v for k, v in moves.items() if v != target}
        elif op == "assign":
            keys = request["meetings"]
            _require(isinstance(keys, list) and 0 < len(keys) <= 1000 and set(keys) <= local)
            for key in keys:
                if target is None:
                    moves.pop(key, None)
                else:
                    moves[key] = target
        else:
            raise ValueError("Unknown collection action")
        _validate(data)
        data["revision"] = secrets.token_hex(12)
        atomic_json(state / "library-collections-v1.json", data)
        return visible(data, local)
