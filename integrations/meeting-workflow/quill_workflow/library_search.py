"""Request-scoped transcript search. Never index, fetch audio or open a folder by name."""
from contextlib import closing, nullcontext
import hashlib
import re
import sqlite3
import unicodedata

from . import cloud_review
from .capture_quality import notice
from .local_deletion import stopped_jobs
from .pipeline import WorkflowError
from .review_library import _Sources, _transcript, _notes, _display_microphone_owner
from .speaker_corrections import load_bundle
from .speaker_identity import attach
from .transcript_sources import effective_attributions, segment_label, remote_microphone_owner


def fold(value):
    # Keep this in sync with the in-meeting finder. No caller-supplied regex.
    value = unicodedata.normalize("NFKD", value)
    if not value.isascii():
        value = "".join(c for c in value if not unicodedata.category(c).startswith("M"))
    return re.sub(r"[\W_]+", " ", value.lower()).strip()


def _snippet(text, position):
    # The normalized offset can differ from the original around punctuation
    # or composed characters. Walk only matches which will actually be shown.
    if len(text) <= 240:
        return text
    offset, separator = 0, False
    for i, char in enumerate(text):
        for letter in unicodedata.normalize("NFKD", char).lower():
            if letter.isalnum():
                offset += int(separator)
                if offset >= position:
                    start = max(0, i - 36)
                    return ("…" if start else "") + text[start:start + 240] + ("…" if start + 240 < len(text) else "")
                separator = False
                offset += 1
            elif offset and not unicodedata.category(letter).startswith("M"):
                separator = True
    return text[:240] + "…"


def matches(turns, query):
    """One hit per matching line, including a phrase split by the transcriber."""
    count, samples = 0, []
    last = None
    for i, turn in enumerate(turns):
        words = fold(turn["text"])
        if last:
            prev, previous = last
            end = prev.get("end")
            if (words and previous and prev["speaker"] == turn["speaker"]
                    and prev.get("source") == turn.get("source") and type(end) is int
                    and 0 <= turn["start"] - end <= 1500 and query not in previous
                    and query not in fold(prev["speaker"])):
                # Don't count a phrase found entirely in the second turn twice.
                pos = (previous + " " + words[:len(query)]).find(query, max(0, len(previous) + 1 - len(query)))
                if 0 <= pos < len(previous):
                    count += 1
                    if len(samples) < 3:
                        samples.append(_hit(prev, i - 1, _snippet(prev["text"] + " " + turn["text"], pos)))
        pos = words.find(query)
        if pos >= 0 or query in fold(turn["speaker"]):
            count += 1
            if len(samples) < 3:
                samples.append(_hit(turn, i, _snippet(turn["text"], max(0, pos))))
        last = turn, words
    return {"count": count, "hits": samples}


def _hit(turn, index, snippet):
    hit = dict(turn=index, start=turn["start"], speaker=turn["speaker"][:160], snippet=snippet)
    if turn.get("source") in ("mic", "system"):
        hit["source"] = turn["source"]
    return hit


def _read(sources, job, query):
    jobs, tasks, removed = sources.rows(job)
    if not jobs or job in removed:
        return None
    transcript, digest, _, _ = _transcript(sources, job)
    if not transcript or not transcript["segments"]:
        return None
    notes = None
    if transcript.get("speaker_labels") == "diarized_v1":
        # Resolve corrected labels exactly as the reader does. Only utterances
        # and their displayed speakers are searched, never notes or coaching.
        notes, _ = _notes(sources, job, tasks.get(job, {}), transcript, digest)
        notes = attach(notes, transcript, load_bundle(sources, job, transcript, notes))
    meta = sources.json(f"recordings/{job}/meta.json", 100_000)
    owner, _ = _display_microphone_owner(sources, job, transcript, meta, selected=True)
    people = effective_attributions(transcript, notes, microphone_owner=owner)
    mic = remote_microphone_owner(transcript) or owner
    turns = (dict(start=t["start_ms"], end=t.get("end_ms"), text=t["text"], source=t.get("source"),
                  speaker=segment_label(t, people, mic)) for t in transcript["segments"])
    result = matches(turns, query)
    if result["count"] and notice(transcript):
        result["warning"] = True
    return result


def _stamp(value):
    return hashlib.sha256(value).digest() if isinstance(value, bytes) else value


def _one(catalog, key, remote, query, snapshots, guard):
    job = catalog.jobs.get(key)
    item = catalog.items.get(job, {})
    if (not item.get("searchable") or remote != bool(item.get("cloud_only"))
            or job in stopped_jobs(catalog.state, job)):
        return None
    # A local search must never turn into a cloud lookup during cleanup.
    context = cloud_review.open_review(catalog.state, job, catalog.config, check=guard) if remote else nullcontext()
    with context as cloud, closing(_Sources(catalog.state)) as sources:
        if remote != bool(cloud) or (not remote and cloud_review.archived(catalog.state, job)):
            return None
        result = _read(sources, job, query)
        if cloud:
            cloud.guard()
        elif cloud_review.archived(catalog.state, job):
            return None
        elif result and result["count"]:
            # At most twelve short-lived sets of fingerprints. Don't keep the
            # transcripts themselves while the remaining page is checked.
            snapshots[key] = {path: _stamp(data) for path, data in sources.cache.items()}
        return result


def search(catalog, body, guard):
    """Bound concurrent work to a page of local meetings or one verified Drive read."""
    if (set(body) != {"query", "ids", "cloud"} or type(body["cloud"]) is not bool
            or not isinstance(body["query"], str) or not 1 <= len(body["query"]) <= 160
            or any(unicodedata.category(c).startswith("C") for c in body["query"])
            or not isinstance(body["ids"], list) or not 1 <= len(body["ids"]) <= (1 if body["cloud"] else 12)
            or not all(isinstance(key, str) and re.fullmatch("[a-f0-9]{24}", key) for key in body["ids"])
            or len(set(body["ids"])) != len(body["ids"])):
        raise ValueError("Invalid transcript search.")
    query = fold(body["query"])
    if not 1 <= len(query) <= 160:
        raise ValueError("Enter a word or speaker name.")
    found, skipped, snapshots = [], [], {}
    for key in body["ids"]:
        guard()
        try:
            result = _one(catalog, key, body["cloud"], query, snapshots, guard)
        except (WorkflowError, sqlite3.Error, OSError, AttributeError,
                KeyError, ValueError, TypeError, RecursionError, OverflowError):
            result = None
        if result is None:
            skipped.append(key)
        elif result["count"]:
            found.append(dict(id=key, **result))
    guard()
    # A correction, replacement or move into cloud storage during a batch
    # invalidates that excerpt. Don't replace it with a different source.
    for key, stamp in snapshots.items():
        try:
            with closing(_Sources(catalog.state)) as fresh:
                if (cloud_review.archived(catalog.state, catalog.jobs[key])
                        or any(_stamp(fresh.read(path)) != value for path, value in stamp.items())):
                    skipped.append(key)
        except (WorkflowError, OSError, ValueError, TypeError):
            skipped.append(key)
    stopped = stopped_jobs(catalog.state)
    if stopped:
        skipped.extend(k for k in body["ids"] if k not in skipped and catalog.jobs.get(k) in stopped)
    if skipped:
        found = [m for m in found if m["id"] not in skipped]
    return dict(results=found, skipped=skipped)
