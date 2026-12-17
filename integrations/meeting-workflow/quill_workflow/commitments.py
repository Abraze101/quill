"""Source-bound steps for the new notes profile. Older notes keep their exact rendering."""
import re
import unicodedata

from .transcript_sources import effective_attributions, remote_microphone_owner, segment_name


INSTRUCTIONS = """
Read through the last turn before deciding what was actually accepted. For each action, cite
the commitment itself and set statement_index to the segment where someone promises the work
or accepts the assignment. Include that index in evidence. Use one action per deliverable,
once, even if repeated, echoed or discussed as a proposal first. Honor corrections, refusals
and withdrawals. Write a short verb and deliverable without the name or deadline in text.
owner_basis is speaker for an explicit first-person commitment (even for unidentified speech),
named for an explicit assignment to another person named in the cited speech, unknown otherwise.
Write owner only for named. For "I'll send the quote" always use speaker and owner null,
even when an earlier introduction gives the person's name. Quill resolves the speaker.
Copy a due phrase verbatim from the evidence only when stated as the deadline for this task.
Leave uncertain or missing owners and deadlines null. Do not turn a request, option, forecast,
conditional offer or unanswered question into a commitment. Keep still-open suggestions in
next_steps with their own statement_index and evidence. Omit rejected and superseded proposals.
Use unknown for collective "we" promises without a named individual or team. Do not infer
agreement from a recording gap. Keep notes factual. Return null for follow_up_draft. Suggested
outreach, sales advice, guesses about intent and descriptions of tone do not belong in notes.
"""

INCOMPLETE = """
This is an excerpt. In every section, distinguish an explicit refusal from an absence of
evidence. Report what was actually said. Missing speech cannot prove that an agreement,
decision, question, or action never happened. Omit conclusions based on such absence, or
explicitly limit them to the available transcript. Do not finish cut-off sentences. Treat
unresolved terms, dates, identities and outcomes outside the excerpt as unknown.
"""


def extend_schema(properties):
    for key in ("actions", "next_steps"):
        item = properties[key]["items"]
        item["properties"]["statement_index"] = {"type": "integer", "minimum": 0}
        if key == "actions":
            item["properties"]["owner_basis"] = {"type": "string", "enum": ["speaker", "named", "unknown"]}
        item["required"] = list(item["properties"])


def _fold(text):
    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


def _spoken(phrase, cited):
    if not isinstance(phrase, str) or not phrase.strip():
        return False
    pattern = r"(?<!\w)" + re.escape(_fold(phrase)) + r"(?!\w)"
    return any(re.search(pattern, _fold(s["text"])) for s in cited)


def _statement(item, segments):
    refs, index = item.get("evidence"), item.get("statement_index")
    if (not isinstance(refs, list) or type(index) is not int or index not in refs
            or any(type(i) is not int or not 0 <= i < len(segments) for i in refs)
            or not segments[index]["text"].strip()):
        raise ValueError("Cite the exact nonempty statement_index in evidence")
    return segments[index]


def _task(text):
    text = re.sub(r"^proposed\s*:\s*", "", _fold(text))
    return tuple(word for word in re.findall(r"\w+", text) if word not in {"a", "an", "the"})


def _direct_promise(text, task, due):
    """Recover a mislabeled self-promise only for a complete, matching verb and object."""
    match = re.search(r"(?:^|[.!?]\s+)(?:yes,?\s+)?i(?:'ll| will) ([^.!?]+)[.!]?$", text)
    if not match or len(task) < 2:
        return False
    words = match[1]
    if due:
        words = re.sub(r"\s+(?:(?:on|by|before|at)\s+)?" + re.escape(_fold(due)) + r"$", "", words)
    return not re.search(r"\b(?:if|unless|provided|assuming|pending|might|maybe|not)\b", words) and _task(words) == task


def _tentative(text):
    # Reject isolated questions, refusals and conditional offers even if the
    # model classified them as work. Avoid reading agreement into another turn.
    value = _fold(text).replace("’", "'")
    return bool(re.match(r"^(?:maybe\b|perhaps\b|what if|could (?:we|you|i)\b|would (?:you|we)\b|"
                         r"should we|can (?:you|someone|we)|if |(?:i|we) (?:could|might|won't|will not)\b)",
                         value) or value.endswith("?") and not re.search(r"\b(?:i'll|i will|we will)\b", value))


def bind(data, transcript):
    """Resolve identities locally. A suggestion cannot supply an owner or a deadline."""
    segments = transcript["segments"]
    # Discard model-supplied self labels before validating suggested names.
    for item in data["actions"]:
        if item.get("owner_basis") in ("speaker", "unknown"):
            item["owner"] = None
    people = effective_attributions(transcript, data)
    mic = remote_microphone_owner(transcript)
    actions, proposals, seen, accepted = [], [], {}, set()
    for item in data["actions"]:
        source = _statement(item, segments)
        basis = item.get("owner_basis")
        if basis not in ("speaker", "named", "unknown"):
            raise ValueError("Each commitment needs an owner_basis")
        if _tentative(source["text"]):
            raise ValueError("Use the acceptance as statement_index. Unaccepted offers belong in next_steps")
        text = _fold(source["text"]).replace("’", "'")
        task = _task(item["text"])
        speaker = segment_name(source, people, mic)
        # Some responses name the speaker from a prior introduction, then
        # fail the verbatim name check on the actual "I will" turn. Keep the
        # local binding so later speaker corrections also correct ownership.
        if (basis != "speaker" and (not item["owner"] or speaker and _fold(item["owner"]) == _fold(speaker))
                and _direct_promise(text, task, item["due"])):
            basis = item["owner_basis"] = "speaker"
        collective = basis == "speaker" and re.search(r"\bwe\b", text) and not re.search(r"\bi\b", text)
        unnamed = basis == "named" and (not _spoken(item["owner"], [source])
                  or _fold(item["owner"]) in {"i", "we", "us", "they", "he", "she", "somebody", "someone"})
        if collective or unnamed:
            item.update(owner=None, owner_basis="unknown")
        elif basis == "speaker":
            item["owner"] = speaker
        cited = [segments[i] for i in item["evidence"]]
        if not _spoken(item["due"], cited):
            item["due"] = None
        # Never collapse identical assignments to two distinct people.
        identity = item["owner"] or source.get("speaker") or item["statement_index"]
        key = task, identity
        if key not in seen:
            seen[key] = len(actions)
            actions.append(item)
            accepted.add(task)
        else:
            previous = actions[seen[key]]
            if item["due"] and (not previous["due"] or item["statement_index"] > previous["statement_index"]):
                actions[seen[key]] = item
    for item in data["next_steps"]:
        _statement(item, segments)
        task = _task(item["text"])
        if task not in accepted:
            text = re.sub(r"^proposed\s*:\s*", "", item["text"].strip(), flags=re.I)
            if not text:
                raise ValueError("Describe the proposal")
            item["text"] = "Proposed: " + text
            proposals.append(item)
            accepted.add(task)
    data.update(actions=actions, next_steps=proposals)


def rows(notes, transcript, *, microphone_owner=None):
    """Derive display facts anew, including after a local speaker correction."""
    if not any("statement_index" in item for key in ("actions", "next_steps") for item in notes.get(key, [])):
        return []
    people = effective_attributions(transcript, notes, microphone_owner=microphone_owner)
    mic = remote_microphone_owner(transcript) or microphone_owner
    result = []
    for key, kind in (("actions", "commitment"), ("next_steps", "suggestion")):
        for item in notes.get(key, []):
            source = _statement(item, transcript["segments"])
            speaker = segment_name(source, people, mic)
            if key == "actions" and item.get("owner_basis") not in ("named", "speaker", "unknown"):
                raise ValueError("Missing commitment owner basis")
            owner = speaker if item.get("owner_basis") == "speaker" else item.get("owner")
            result.append({"kind": kind, "text": item["text"].removeprefix("Proposed: "),
                           "speaker": speaker, "owner": owner, "due": item.get("due"),
                           "start_ms": source["start_ms"], "statement_index": item["statement_index"]})
    return result


def source_label(row):
    seconds = row["start_ms"] // 1000
    return f"{seconds // 60:02d}:{seconds % 60:02d} · {row['speaker'] or 'Unknown speaker'}"


def line(row):
    if row["kind"] == "suggestion":
        return f"Proposed · {row['text']}  ({source_label(row)})"
    return (f"Committed · {row['text']}  ({source_label(row)})"
            f"  ·  Owner {row['owner'] or 'unknown'}  ·  Due {row['due'] or 'unknown'}")
