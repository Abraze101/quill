"""Frame-exact, bounded slices of Quill's uncompressed recording formats."""
from dataclasses import dataclass
import io
import struct

from .library_audio import _caf


class Unsupported(Exception):
    """A legacy format may still work with the full-file player."""


@dataclass(frozen=True)
class PCM:
    data: int
    total: int
    rate: int
    width: int
    channels: int
    bits: int
    encoding: int

    def window(self, start_ms, frame, *, short=False):
        # A seek fetches a small first window. Continuations always start at
        # an exact source frame, including at non-integral frames/ms rates.
        first = frame if frame is not None else start_ms * self.rate // 1000
        if not 0 <= first < self.total:
            raise IndexError()
        if frame is None:
            seconds, limit = 8, 1536 * 1024
        else:
            seconds, limit = (10 if short else 20), 4096 * 1024
        count = min(self.total - first, self.rate * seconds, limit // self.width)
        size = count * self.width
        header = struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", size + 36, b"WAVE", b"fmt ", 16,
                             self.encoding, self.channels, self.rate, self.rate * self.width,
                             self.width, self.bits, b"data", size)
        return first, count, self.data + first * self.width, size, header


def _wave(audio, size):
    riff, length, wave = struct.unpack("<4sI4s", audio.read(12))
    if riff != b"RIFF" or wave != b"WAVE" or length + 8 != size:
        raise Unsupported()
    desc = None
    while audio.tell() + 8 <= size:
        kind, length = struct.unpack("<4sI", audio.read(8))
        start = audio.tell()
        if start + length > size:
            break
        if kind == b"fmt " and length >= 16:
            encoding, channels, rate, byte_rate, width, bits = struct.unpack("<HHIIHH", audio.read(16))
            if byte_rate != rate * width:
                raise Unsupported()
            desc = rate, width, channels, bits, encoding
        if kind == b"data" and desc:
            return start, length, desc
        audio.seek(start + length + length % 2)
    raise Unsupported()


def parse(prefix, size, suffix):
    # Never scan an unbounded metadata chunk or trust the meeting's duration.
    audio = io.BytesIO(prefix)
    try:
        if suffix == ".caf":
            desc, data, length = _caf(audio, size)
            rate, codec, flags, width, frames, channels, bits = desc
            if codec != b"lpcm" or flags not in (2, 3) or frames != 1:
                raise Unsupported()
            encoding = 3 if flags == 3 else 1
        elif suffix == ".wav":
            data, length, (rate, width, channels, bits, encoding) = _wave(audio, size)
        else:
            raise Unsupported()
        if (not 1000 <= rate <= 384000 or int(rate) != rate or not 1 <= channels <= 8
                or encoding not in (1, 3) or bits not in (16, 24, 32) or (encoding == 3 and bits != 32)
                or width != channels * bits // 8 or not length or length % width or data > len(prefix)):
            raise Unsupported()
        return PCM(data, length // width, int(rate), width, channels, bits, encoding)
    except (struct.error, ValueError, OverflowError) as error:
        raise Unsupported() from error
