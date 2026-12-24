"""Bounded capture evidence and a fixed, deterministic reader notice.

Device errors and caller-supplied warning prose never become export content.
An absent field is the legacy contract, not proof of a complete recording.
"""

from fractions import Fraction
import math

NOTICE = "Some audio was interrupted or could not be captured. The transcript and notes may be incomplete."
TRANSCRIPTION_NOTICES = {
    "mic": "Quill could not transcribe the microphone track. The transcript and notes may be incomplete.",
    "system": "Quill could not transcribe the system audio track. The transcript and notes may be incomplete.",
}
_SOURCES = ("mic", "system")
BRIEF_SYSTEM_GAP_MS = 50
TOTAL_SYSTEM_GAP_MS = 250
# These thresholds only control attention after filing. They never allow deletion.
NOTICE_GAP_SECONDS = 5
NOTICE_TOTAL_SECONDS = 10
NOTICE_SHARE = Fraction(1, 20)
_GAP_REASONS = {
    "mic": ("capture_gap", "audio_device_changed", "microphone_buffers_stopped"),
    "system": ("capture_gap", "audio_device_changed", "system_audio_buffers_stopped"),
}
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


def _padded_frames(track, gap):
    """Return exact boundaries only for a measured gap padded by the recorder."""
    if not isinstance(gap, dict) or gap.get("silence_inserted") is not True:
        return None
    start, end = gap.get("start_seconds"), gap.get("end_seconds")
    if not (_seconds(start) and _seconds(end) and start < end <= track["duration_seconds"]):
        return None
    rate = track["sample_rate"]
    first, last = round(start * rate), round(end * rate)
    if abs(first - start * rate) > 0.001 or abs(last - end * rate) > 0.001 or last <= first:
        return None
    return first, last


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
        bounds = _padded_frames(system, gap)
        if (not bounds or gap.get("reason") != "capture_gap" or offset + gap["start_seconds"] < 0
                or offset + gap["end_seconds"] > mic["duration_seconds"]):
            return False
        # Use the recorder's frame boundaries. Adjacent entries could split a
        # single long dropout into apparently acceptable pieces.
        first, last = bounds
        if first <= previous_end or (last - first) * 1000 > rate * BRIEF_SYSTEM_GAP_MS:
            return False
        total += last - first
        previous_end = last
    return total == frames


def _measured_gaps(track, source):
    """Account for every padded frame, including a paired system restart marker."""
    rate = track["sample_rate"]
    total, previous_end = 0, -1
    events = iter(track["interruptions"])
    for gap in events:
        if not isinstance(gap, dict) or gap.get("reason") not in _GAP_REASONS[source]:
            return False
        # SystemAudioSink records the recovery attempt before the measured interval.
        # An open-ended marker alone cannot tell us how long audio was missing.
        if source == "system" and gap.get("silence_inserted") is False:
            marker, gap = gap, next(events, None)
            if (not isinstance(gap, dict) or marker["reason"] == "capture_gap" or "end_seconds" in marker
                    or type(marker.get("attempt")) is not int or not 1 <= marker["attempt"] <= 3
                    or not _seconds(marker.get("start_seconds")) or marker["start_seconds"] != gap.get("start_seconds")
                    or marker["reason"] != gap.get("reason")):
                return False
        bounds = _padded_frames(track, gap)
        if not bounds:
            return False
        first, last = bounds
        if first <= previous_end or last - first > rate * NOTICE_GAP_SECONDS:
            return False
        total += last - first
        previous_end = last
    return total == track["silence_frames"]


def warning_only_gap(transcript, metadata):
    """A small known loss may keep a filed meeting local without a processing alert."""
    quality = validated_quality(transcript)
    if not quality or unavailable_track(transcript) or not isinstance(metadata, dict):
        return False
    affected = transcript["capture_quality"]["affected_sources"]
    if len(affected) != len(quality["affected_sources"]):
        return False
    budget = NOTICE_TOTAL_SECONDS
    lost = 0
    for source in _SOURCES:
        track = metadata.get(source + "_capture")
        if (not _consistent_track(track, system=source == "system")
                or track.get("received_audio", source == "mic") is not True
                or track.get("coverage_complete") is not (source not in affected)
                or bool(track["interruptions"]) != (source in affected)
                or not _measured_gaps(track, source)):
            return False
        rate, frames = track["sample_rate"], track["silence_frames"]
        lost += Fraction(frames, rate)
        budget = min(budget, NOTICE_SHARE * Fraction(track["captured_frames"] + frames, rate))
    return 0 < lost <= budget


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


def unreported_interruptions(transcript, metadata):
    """Do not let a missing warning turn a recorder-reported gap into a clean capture."""
    stated = (validated_quality(transcript) or {}).get("affected_sources", [])
    if not isinstance(metadata, dict):
        raise ValueError("Invalid capture metadata")
    for source in _SOURCES:
        key = source + "_capture"
        if key not in metadata or source in stated:
            continue
        track = metadata[key]
        if (not isinstance(track, dict) or track.get("coverage_complete", True) is not True
                or track.get("received_audio", True) is not True or "error" in track
                or any(track.get(name) for name in ("errors", "error_count", "interruptions",
                                                     "interruption_count", "silence_frames"))):
            return True
    return False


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
