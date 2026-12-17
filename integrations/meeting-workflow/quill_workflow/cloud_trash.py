"""Reversible, single-meeting Mac Trash move. Never unlink meeting content."""
from datetime import datetime
import json
import os
from pathlib import Path
import re
import secrets
import stat

from .cloud_drive import digest, private_dir, require
from .cloud_review import save
from .local_deletion import _directory, _tree, trash_directory
from .pipeline import atomic_json, read_json

# Generated artifacts only. A surprise attachment, symlink, hard link or second
# recording is an instruction to keep the entire local set.
_CAPTURE = {"meta.json", "transcript.json", "transcript.md", "speaker-activity.json",
            ".recording-safety.lock", "recording-safety.json", ".meeting-files-v1.json", ".meeting-files.lock",
            ".quill-capture.lock", "transcribe.log", ".DS_Store"}
_RECEIPTS = {stage + "-receipt.json" for stage in
             ("notes", "route", "archive", "publish", "processing_media", "processing_notes")}
_PROOF = {"drive-archive.json", "drive-publish.json", "drive-meeting.json"}
_STORED = _RECEIPTS | _PROOF | {"processing/" + name for name in _PROOF | {"move.json", "cleanup.json"}}
_EXTRA = {"notes", "speakers", "speakers/history", "input", "processing", "input/transcript.json",
          "drive-upload.lock", "processing/drive-upload.lock", "speaker-context-status.json", "speaker-context.json",
          "route.json", "notes/notes.md", "notes/notes.json", "notes/provenance.json", "notes/source-transcript.json",
          "notes/transcript-reviewed.md", "notes/speaker-context.json", "speakers/notes.json",
          "speakers/notes-reviewed.md", "speakers/transcript-reviewed.md", "speakers/notes-status.json",
          "speakers/notes-binding.json", "speakers/review.json", "speakers/corrections.json"}


def _identity(path):
    info = _directory(path)
    return [info.st_dev, info.st_ino]


def _inventory(path):
    snapshot = _tree(path, strict=True)
    paths = set()
    for name, _, _, mode, *_ in snapshot["entries"]:
        paths.add(name)
        info = (path / name).lstat()
        require(info.st_uid == os.getuid() and (stat.S_ISDIR(mode) or info.st_nlink == 1),
                "The local folder changed or has linked files")
    return paths, digest(json.dumps(sorted(snapshot["entries"])).encode())


def inventory(state, source, job, media, manifest):
    paths = [source, state / "recordings" / job, state / "results" / job]
    sources, spool, outputs = [_inventory(path) for path in paths]
    require(not any(os.path.lexists(path / ".meeting-files.lock") for path in paths[1:]))
    require(media <= sources[0] <= _CAPTURE | media and
            spool[0] == set(manifest) | {"manifest.json"} and
            _RECEIPTS | _PROOF <= outputs[0] and
            all(name in _STORED | _EXTRA or re.fullmatch(r"speakers/history/[a-f0-9]{64}\.json", name)
                for name in outputs[0]), "Unexpected files in the local meeting")
    ids = [_identity(p) for p in paths]
    require(len({x[0] for x in ids} | {state.stat().st_dev}) == 1 and len({x[1] for x in ids}) == 3,
            "The local recording and the queue must be on the same volume")
    return [{"id": i, "tree": tree[1]} for i, tree in zip(ids, (sources, spool, outputs))]


def redact(body):
    for op in body.get("operations", {}).values():
        op.get("resumable", {}).pop("session_uri", None)
        op.get("fill", {}).pop("requests", None)
    return body


def _proof(source, destination):
    """Retain small receipt evidence, never Google edit bodies or resumable session URLs."""
    for name in sorted(_STORED):
        path = source / name
        if not path.exists():
            continue
        require(not path.is_symlink() and path.resolve() == path and path.is_file())
        target = destination / name
        target.parent.mkdir(exist_ok=True, mode=0o700)
        if name in _RECEIPTS or name in ("processing/cleanup.json", "processing/move.json"):
            with target.open("xb") as out:
                out.write(path.read_bytes())
                out.flush()
                os.fsync(out.fileno())
            continue
        atomic_json(target, redact(read_json(path)))


def _location(state, job, ticket):
    move = ticket["move"]
    require(re.fullmatch("[a-f0-9]{24}", move["nonce"]))
    base = private_dir(state)
    label = move["label"]
    require(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}\.[0-9]{2}\.[0-9]{2}", label))
    wrapper = base / ("Quill meeting " + label + " - " + move["nonce"])
    receipt = base / ("filing-" + move["nonce"])
    return wrapper, receipt, state / "results" / job


def _check(path, wanted):
    require(_identity(path) == wanted["id"] and _inventory(path)[1] == wanted["tree"],
            "The local folder changed while verifying Drive")


def _rename(source, target, identity):
    require(not os.path.lexists(target) and _identity(source) == identity)
    _directory(source.parent)
    _directory(target.parent)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    src = os.open(source.parent, flags)
    try:
        dst = os.open(target.parent, flags)
        try:
            info = os.stat(source.name, dir_fd=src, follow_symlinks=False)
            require([info.st_dev, info.st_ino] == identity and stat.S_ISDIR(info.st_mode))
            os.rename(source.name, target.name, src_dir_fd=src, dst_dir_fd=dst)
        finally:
            os.close(dst)
    finally:
        os.close(src)
    require(_identity(target) == identity)


def _complete(state, ticket, *, check_trash=False):
    wrapper, _, _ = _location(state, ticket["job"], ticket)
    ticket.pop("move", None)
    ticket.update(phase="cloud", issue=None, check_trash=check_trash, recovery_name=wrapper.name)
    save(state, ticket)


def recover(state, job, ticket, expected_source):
    """Restore interrupted local staging. Never infer that a new source may be moved."""
    move = ticket["move"]
    wrapper, shell, result = _location(state, job, ticket)
    require(move["source"] == str(expected_source) and expected_source.parent == Path(move["root"])
            and expected_source.parent.resolve(strict=True) == expected_source.parent and len(move["trees"]) == 3)
    if not os.path.lexists(wrapper):
        require(ticket["phase"] == "dispatching" and _identity(result) == move["shell"])
        _complete(state, ticket, check_trash=True)
        return
    require(_identity(wrapper) == move["wrapper"])
    source = Path(move["source"])
    require(source.is_absolute() and source.parent == Path(move["root"]))
    if os.path.lexists(result) and _identity(result) == move["shell"]:
        _rename(result, shell, move["shell"])
    for path, sub, expected in reversed(list(zip([source, state / "recordings" / job, result],
                                                ("Original", "Processing", "Review"), move["trees"]))):
        staged = wrapper / sub
        if os.path.lexists(staged):
            _check(staged, expected)
            _rename(staged, path, expected["id"])
        require(_identity(path) == expected["id"])
    ticket.update(phase="verified", issue="local")
    ticket.pop("move")
    save(state, ticket)
    # A recovery never erases the staged receipts or any recording.
    if not any(wrapper.iterdir()):
        wrapper.rmdir()


def move_to_trash(state, job, source, trees, ticket, guard, *, trash=trash_directory):
    nonce = secrets.token_hex(12)
    label = datetime.fromtimestamp(ticket["summary"]["recorded_at"]).strftime("%Y-%m-%d %H.%M.%S")
    ticket["move"] = {"source": str(source), "root": str(source.parent), "nonce": nonce, "trees": trees, "label": label}
    wrapper, shell, result = _location(state, job, ticket)
    shell.mkdir(mode=0o700)
    _proof(result, shell)
    wrapper.mkdir(mode=0o700)
    ticket["move"].update(wrapper=_identity(wrapper), shell=_identity(shell))
    guard()
    ticket.update(phase="moving")
    save(state, ticket)
    try:
        for path, sub, expected in zip([source, state / "recordings" / job, result],
                                       ("Original", "Processing", "Review"), trees):
            guard()
            _check(path, expected)
            _rename(path, wrapper / sub, expected["id"])
        _rename(shell, result, ticket["move"]["shell"])
        guard()
        require(set(p.name for p in wrapper.iterdir()) == {"Original", "Processing", "Review"})
        for sub, expected in zip(("Original", "Processing", "Review"), trees):
            _check(wrapper / sub, expected)
        ticket.update(phase="dispatching")
        save(state, ticket)
        destination = Path(trash(wrapper))
        require(not os.path.lexists(wrapper) and _identity(destination) == ticket["move"]["wrapper"])
    except Exception:
        recover(state, job, ticket, source)
        if ticket["phase"] == "cloud":
            return
        raise
    _complete(state, ticket)
