"""Bounded capture evidence and a fixed, deterministic reader notice.

Device errors and caller-supplied warning prose never become export content.
An absent field is the legacy contract, not proof of a complete recording.
"""

import math

NOTICE = "Some audio was interrupted or could not be captured. The transcript and notes may be incomplete."
TRANSCRIPTION_NOTICES = {
    "mic": "Quill could not transcribe the microphone track. The transcript and notes may be incomplete.",
    "system": "Quill could not transcribe the system audio track. The transcript and notes may be incomplete.",
}
_SOURCES = ("mic", "system")
BRIEF_SYSTEM_GAP_MS = 50
TOTAL_SYSTEM_GAP_MS = 250
# SystemAudioSink keeps at most 48 entries and counts every interruption.
_MAX_SYSTEM_EVENTS = 48


def _seconds(value):
    return type(value) in (int, float) and 0 <= value < 1e9


def _consistent_track(track, *, system):
    """Check the recorder's counters against the timeline, including inserted silence."""
    if not isinstance(track, dict) or track.get("errors") != [] or "error" in track:
        return False
    if any(type(track.get(k)) is not int or not 0 <= track[k] < 2 ** 53
           for k in ("sample_rate", "captured_frames", "silence_frames")):
        return False
    # The system sink reports separate totals because it bounds the event lists.
    events = track.get("interruptions")
    if not isinstance(events, list) or len(events) > _MAX_SYSTEM_EVENTS:
        return False
    for key, expected in (("error_count", 0), ("interruption_count", len(events))):
        if (system or key in track) and (type(track.get(key)) is not int or track[key] != expected):
            return False
    return (track["sample_rate"] > 0 and track["captured_frames"] > 0
            and _seconds(track.get("duration_seconds")) and _seconds(track.get("capture_start_offset_seconds"))
            and math.isclose(track["duration_seconds"] * track["sample_rate"],
                             track["captured_frames"] + track["silence_frames"], rel_tol=0, abs_tol=0.5))


def brief_system_gap(transcript, metadata):
    """Allow verification after small padded gaps. Preserve the transcript warning."""
    if (validated_quality(transcript) is None or unavailable_track(transcript) is not None
            or transcript["capture_quality"]["affected_sources"] != ["system"]
            or not isinstance(metadata, dict)):
        return False
    mic, system = metadata.get("mic_capture"), metadata.get("system_capture")
    if not _consistent_track(mic, system=False) or not _consistent_track(system, system=True):
        return False
    if (mic.get("coverage_complete") is not True or mic["silence_frames"] or mic.get("interruptions") != []
            or system.get("received_audio") is not True or system.get("coverage_complete") is not False
            or not system["interruptions"]):
        return False
    rate, frames = system["sample_rate"], system["silence_frames"]
    if not 0 < frames * 1000 <= rate * TOTAL_SYSTEM_GAP_MS:
        return False
    offset = system["capture_start_offset_seconds"] - mic["capture_start_offset_seconds"]
    total = 0
    previous_end = -1
    for gap in system["interruptions"]:
        if (not isinstance(gap, dict) or gap.get("reason") != "capture_gap"
                or gap.get("silence_inserted") is not True):
            return False
        start, end = gap.get("start_seconds"), gap.get("end_seconds")
        if not (_seconds(start) and _seconds(end) and start < end <= system["duration_seconds"]
                and 0 <= offset + start and offset + end <= mic["duration_seconds"]):
            return False
        # Use the recorder's frame boundaries. Adjacent entries could split a
        # single long dropout into apparently acceptable pieces.
        first, last = round(start * rate), round(end * rate)
        if (abs(first - start * rate) > 0.001 or abs(last - end * rate) > 0.001
                or first <= previous_end or not 0 < (last - first) * 1000 <= rate * BRIEF_SYSTEM_GAP_MS):
            return False
        total += last - first
        previous_end = last
    return total == frames


def validated_quality(transcript):
    """Return canonical capture evidence, or None for unchanged legacy input."""
    if not isinstance(transcript, dict):
        raise ValueError("Transcript must be an object")
    if "capture_quality" not in transcript:
        return None
    quality = transcript["capture_quality"]
    if (not isinstance(quality, dict) or set(quality) != {"status", "affected_sources"}
            or quality.get("status") != "incomplete"):
        raise ValueError("Capture quality must contain only incomplete status and affected sources")
    sources = quality.get("affected_sources")
    if (not isinstance(sources, list) or not 1 <= len(sources) <= 2
            or any(not isinstance(source, str) or source not in _SOURCES for source in sources)):
        raise ValueError("Capture quality needs one or two microphone or system sources")
    return {"status": "incomplete", "affected_sources": [source for source in _SOURCES if source in sources]}


def unavailable_track(transcript):
    """Transcription errors are distinct from capture gaps and speaker identification."""
    if "transcription_failed_sources" not in transcript:
        return None
    sources = transcript["transcription_failed_sources"]
    if not isinstance(sources, list) or len(sources) != 1 or sources[0] not in _SOURCES:
        raise ValueError("Partial transcription needs exactly one missing source")
    if "no_speech_detected" in transcript:
        raise ValueError("A failed track cannot establish silence")
    return sources[0]


def notice(transcript):
    messages = [NOTICE] if validated_quality(transcript) is not None else []
    source = unavailable_track(transcript)
    if source:
        messages.append(TRANSCRIPTION_NOTICES[source])
    return " ".join(messages) or None


def validate_note_notice(notes, transcript):
    """Keep the fixed notice outside model-authored findings and their evidence."""
    if not notice(transcript):
        return

    def contains(value):
        if isinstance(value, str):
            return NOTICE in value or any(warning in value for warning in TRANSCRIPTION_NOTICES.values())
        if isinstance(value, dict):
            return any(contains(item) for item in value.values())
        if isinstance(value, list):
            return any(contains(item) for item in value)
        return False

    if contains(notes):
        raise ValueError("Omit the capture-quality notice from note fields; the exporter adds it once")


def with_summary_notice(sections, transcript):
    """Keep native notes-only sharing and combined documents equally explicit."""
    warning = notice(transcript)
    return dict(sections, SUMMARY=warning + "\n\n" + sections["SUMMARY"]) if warning else sections
