"""Play only frozen channels of the selected job. Serve ranges from local media."""
from contextlib import closing, contextmanager
import hashlib
import mimetypes
import os
from pathlib import Path
import re
import stat
import struct
import subprocess
import tempfile

from .recent_library import local_folder
from .review_library import _Sources, _recording_files


def _offset(meta, source):
    offsets = meta.get("start_offset_ms")
    ms = offsets.get(source) if isinstance(offsets, dict) else None
    return ms if type(ms) is int and 0 <= ms <= 31_536_000_000 else 0


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _verify(stream, expected):
    info = os.fstat(stream.fileno())
    if (not isinstance(expected, dict) or not stat.S_ISREG(info.st_mode)
            or info.st_size != expected.get("size") or not info.st_size or info.st_nlink != 1):
        raise KeyError("Recording changed")
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
    if (digest.hexdigest() != expected.get("sha256")
            or _identity(info) != _identity(os.fstat(stream.fileno()))):
        raise KeyError("Recording changed")
    stream.seek(0)


def _open(fd, name):
    return os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb")


@contextmanager
def _capture(state, job, root, item):
    directory = local_folder(item, root)
    if not directory:
        raise KeyError("No local recording")
    with closing(_Sources(state)) as sources:
        rows, _, removed = sources.rows(job, index=True)
        if job in removed or len(rows) != 1:
            raise KeyError("Recording removed")
        manifest = sources.json(f"recordings/{job}/manifest.json", 1_000_000)
        meta = sources.json(f"recordings/{job}/meta.json", 100_000)
        if not isinstance(manifest, dict) or not isinstance(meta, dict):
            raise KeyError("Missing capture data")
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in directory.relative_to(root).parts:
            child = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        with _open(fd, "meta.json") as source:
            if os.fstat(source.fileno()).st_size > 100_000:
                raise KeyError("Invalid recording metadata")
            _verify(source, manifest.get("meta.json"))
        yield fd, manifest, meta
    finally:
        os.close(fd)


def tracks(state, job, root, item):
    result = []
    try:
        with _capture(state, job, root, item) as (folder, manifest, meta):
            for track in _recording_files(meta):
                source, name = track["kind"], track["name"]
                if source not in ("mic", "system") or not isinstance(manifest.get(name), dict):
                    continue
                try:
                    info = os.stat(name, dir_fd=folder, follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == manifest[name].get("size"):
                    result.append(dict(source=source, offset=_offset(meta, source)))
    except (KeyError, ValueError, OSError):
        return []
    return result


@contextmanager
def _opened_audio(catalog, key, source):
    job = catalog.jobs[key]
    with _capture(catalog.state, job, catalog.root, catalog.items[job]) as (folder, manifest, meta):
        name = next((entry["name"] for entry in _recording_files(meta)
                     if entry["kind"] == source and source in ("mic", "system")), None)
        if not name:
            raise KeyError("Unknown audio track")
        with _open(folder, name) as audio:
            _verify(audio, manifest.get(name))
            yield audio, Path(name).suffix.lower()


def _aac_copy(audio):
    # Remux on demand. Unlink the temporary container before streaming it.
    with tempfile.TemporaryDirectory(prefix="quill-audio-") as folder:
        path = Path(folder) / "audio.m4a"
        try:
            os.lseek(audio.fileno(), 0, os.SEEK_SET)
            subprocess.run(["/usr/bin/afconvert", "-f", "m4af", "-d", "0",
                            f"/dev/fd/{audio.fileno()}", str(path)], pass_fds=(audio.fileno(),),
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=90, check=True)
        except (OSError, subprocess.SubprocessError):
            raise ValueError("Could not prepare playback") from None
        return path.open("rb")


def _caf(audio, size):
    if audio.read(8) != b"caff\0\1\0\0":
        raise ValueError("Invalid CAF")
    description = None
    while audio.tell() + 12 <= size:
        kind, length = struct.unpack(">4sq", audio.read(12))
        start = audio.tell()
        if kind == b"data" and length == -1:
            length = size - start
        if length < 0 or start + length > size:
            break
        if kind == b"desc" and length == 32:
            description = struct.unpack(">d4sIIIII", audio.read(32))
        if kind == b"data" and description and length >= 4:
            return description, start + 4, length - 4
        audio.seek(start + length)
    raise ValueError("Unsupported CAF")


@contextmanager
def _playback(audio, suffix):
    size = os.fstat(audio.fileno()).st_size
    if suffix != ".caf":
        yield audio, mimetypes.guess_type("audio" + suffix)[0] or "application/octet-stream", b"", 0, size
        return
    (sample_rate, codec, flags, bytes_per_packet, frames_per_packet, channels, bits), start, length = _caf(audio, size)
    if codec == b"aac ":
        with _aac_copy(audio) as media:
            yield media, "audio/mp4", b"", 0, os.fstat(media.fileno()).st_size
        return
    if (codec != b"lpcm" or flags not in (2, 3) or frames_per_packet != 1 or not 1 <= channels <= 8
            or bits not in (16, 24, 32) or bytes_per_packet != channels * bits // 8
            or not 1000 <= sample_rate <= 384000 or length > 0xffffffff - 36):
        raise ValueError("Unsupported PCM recording")
    # Present the existing little-endian PCM payload as a byte-range-addressable WAV.
    header = struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", length + 36, b"WAVE", b"fmt ", 16,
                         3 if flags == 3 else 1, channels, int(sample_rate),
                         int(sample_rate) * bytes_per_packet, bytes_per_packet, bits, b"data", length)
    yield audio, "audio/wav", header, start, length + len(header)


def _range(header, size):
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", header)
    if not match or not any(match.groups()) or max(map(len, match.groups())) > 20:
        raise ValueError("Invalid range")
    left, right = match.groups()
    start = int(left) if left else max(0, size - int(right))
    end = min(int(right), size - 1) if left and right else size - 1
    if not 0 <= start <= end < size:
        raise ValueError("Range outside file")
    return start, end


def serve_audio(handler, catalog, key, source, guard, *, head=False, token=None):
    if token:
        from .library_cloud_audio import opened
        stream = opened(catalog, key, source, token, guard)
    else:
        stream = _opened_audio(catalog, key, source)
    try:
        with stream as (audio, suffix), _playback(audio, suffix) as (media, mime, header, offset, size):
            guard()
            request_range = handler.headers.get("Range")
            start, end = 0, size - 1
            if request_range:
                try:
                    start, end = _range(request_range, size)
                except ValueError:
                    handler.send_response(416)
                    handler.send_header("Content-Range", f"bytes */{size}")
                    handler.send_header("Content-Length", "0")
                    handler.end_headers()
                    return
            handler.send_response(206 if request_range else 200)
            handler.send_header("Content-Type", mime)
            if not token:
                handler.send_header("Accept-Ranges", "bytes")
            handler.send_header("Content-Length", str(end - start + 1))
            if request_range:
                handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            handler.end_headers()
            if head:
                return
            if start < len(header):
                handler.wfile.write(header[start:end + 1])
            position = max(start, len(header))
            media.seek(offset + position - len(header))
            remaining = end - position + 1
            while remaining > 0:
                chunk = media.read(min(remaining, 128 * 1024))
                if not chunk:
                    break
                handler.wfile.write(chunk)
                remaining -= len(chunk)
    except (BrokenPipeError, ConnectionResetError):
        return
    except (KeyError, FileNotFoundError, NotADirectoryError):
        handler.send_error(404, "Audio track not available")
    except (OSError, ValueError, struct.error):
        handler.send_error(415, "Audio format not available for playback")
