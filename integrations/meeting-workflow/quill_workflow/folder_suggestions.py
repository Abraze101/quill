"""Private, advisory subfolder hints. Never return a route or change an approval."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from .capture_quality import notice


# Only strong phrases earn a local label. The routing adapter handles broader
# language and decides ownership. A bare word like "sales" is never sufficient.
_RULES = {
    "discovery": (r"discovery (?:call|meeting)|new prospect|sales (?:demo|proposal)|"
                  r"(?:walk|take) you through our (?:pricing|packages)|quote for your team",
                  ("sales", "sales meetings"), "The call covers a prospective customer or a sales proposal."),
    "delivery": (r"(?:client|customer) (?:kickoff|kick off|onboarding|delivery|status update)|"
                 r"(?:existing|current|paying) (?:client|customer)|signed (?:client|customer)",
                 ("clients", "client meetings", "client delivery"), "The call covers work for an existing client."),
    "internal": (r"internal (?:planning|debrief|review|strategy|team meeting)|"
                 r"our (?:own )?(?:ad spend|sales process|sales pipeline|team priorities)|"
                 r"(?:coach|coaching|advising) (?:us|our team) on",
                 ("internal", "internal meetings"), "The discussion is about the team’s own work."),
    "mentoring": (r"our mentees?|mentorship (?:cohort|students?|participants?)|"
                  r"(?:coaching|mentoring) our (?:students?|members?|cohort)",
                  ("mentorship and coaching", "coaching and mentorship", "mentorship"),
                  "The team is providing coaching or mentorship."),
    "community": (r"community (?:members?|workshop|meetup|event|roundtable|kickoff)|"
                  r"(?:member|members only) (?:meetup|event|roundtable)",
                  ("community", "community meetings"), "The discussion is about a community activity."),
}
_SIGNALS = {key: re.compile(r"\b(?:" + rule + r")\b") for key, (rule, _, _) in _RULES.items()}
_UNCERTAIN = re.compile(r"\b(?:not|never|no|isn t|don t|wasn t|won t|if|unless|might|maybe|"
                        r"hypothetical|example|imagine|pretend|role play|roleplay|practice|mock|script|"
                        r"quoted|instead|correction|scratch that|cancelled)\b")
_DIRECTIVE = re.compile(r"\b(?:file|save|move|route|put|upload|store) (?:it|this|the|our|today)\b.{0,48}"
                        r"\b(?:under|into|in|to|folder)\b")


def _plain(text):
    return re.sub(r"[\W_]+", " ", text.casefold()).strip()


def _children(parent, companies):
    for company in companies:
        chain = company.get("drive_folder_path", [])
        if (len(chain) == 2 and chain[0]["drive_folder_id"] == parent["drive_folder_id"]
                and chain[0]["name"] == parent["name"]):
            yield company


def context(transcript, companies, plan):
    """Store only a category, known parent key and a map fingerprint if available."""
    try:
        return _context(transcript, companies, plan)
    except (ValueError, AttributeError, TypeError, KeyError, OverflowError, RecursionError):
        # Optional metadata must never block a human choice or a filing retry.
        return None


def _context(transcript, companies, plan):
    from .routing import _INJECTION, _names
    roots = [c for c in companies if "drive_folder_path" not in c and c["id"] != "general"]
    parents = [p for p in roots if any(_children(p, companies))]
    if not parents or notice(transcript):
        return None
    scope = "single"
    if plan is not None:
        if not isinstance(plan, dict) or not re.fullmatch("[0-9a-f]{64}", str(plan.get("revision"))):
            return None
        assignments = plan.get("assignment")
        if not isinstance(assignments, dict) or any(
                assignments.get(p["id"]) not in ("primary", "secondary") or
                any(assignments.get(c["id"]) != assignments[p["id"]] for c in _children(p, companies))
                for p in parents):
            return None
        scope = hashlib.sha256(plan["revision"].encode()).hexdigest()
    parts = transcript["segments"]
    if len(parts) > 12000 or sum(len(s["text"]) for s in parts) > 500000:
        return None
    full = " ".join(s["text"] for s in parts)
    if _INJECTION.search(full):
        return None
    text = _plain(full)
    if _DIRECTIVE.search(text):
        return None
    found = set()
    for segment in parts:
        line = _plain(segment["text"])
        matches = {k for k, pattern in _SIGNALS.items() if pattern.search(line)}
        if matches and _UNCERTAIN.search(line):
            return None
        found.update(matches)
    if len(found) != 1:
        return None
    # A second company's name or a shared alias makes this a weak example.
    owners = [r for r in roots if any(re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", full, re.I)
                                      for name in _names(r))]
    if len(owners) > 1 or owners and owners[0] not in parents:
        return None
    return dict(purpose=found.pop(), scope=scope, owner=owners[0]["id"] if owners else None)


def _history(db, record, context, stopped, family):
    # Read only approved choice metadata. Never read earlier text, model
    # explanations or participants. Duplicate inputs count just once.
    query = """
        SELECT job, json_extract(record,'$.transcript_sha256'), json_extract(record,'$.approved_route.company_id'),
               json_extract(record,'$.approved_route.drive_folder_id'), json_extract(record,'$.folder_context.owner')
        FROM routing_reviews WHERE json_extract(record,'$.status')='approved'
        AND json_extract(record,'$.decision_source')='user' AND json_extract(record,'$.untranscribed_source') IS NULL
        AND json_extract(record,'$.company_map_sha256')=? AND json_extract(record,'$.folder_context.scope')=?
        AND json_extract(record,'$.folder_context.purpose')=?
        ORDER BY json_extract(record,'$.updated_at') DESC LIMIT 60
    """
    choices, inputs = set(), set()
    for job, digest, choice, folder, owner in db.execute(query, (record["company_map_sha256"], context["scope"],
                                                               context["purpose"])):
        if (job in stopped or job == record["job"] or not digest or digest == record["transcript_sha256"]
                or choice not in family or family[choice]["drive_folder_id"] != folder
                or owner and owner != record["suggestion"]["company_id"]):
            continue
        choices.add(choice)
        inputs.add(digest)
    return choices, len(inputs)


def _hint(db, state, record):
    from .local_deletion import stopped_jobs
    context = record.get("folder_context")
    model = record.get("suggestion")
    if (record["status"] != "pending" or not context or not model or record.get("untranscribed_source")
            or model["confidence"] not in ("high", "medium") or model["ambiguous"] or not model["evidence"]
            or (model.get("explicit_basis") or {}).get("kind") == "filing_request"):
        return None
    companies = record["companies"]
    parent = next((c for c in companies if c["id"] == model["company_id"]), None)
    if (not parent or "drive_folder_path" in parent or parent["id"] == "general"
            or context["owner"] and context["owner"] != parent["id"]):
        return None
    children = list(_children(parent, companies))
    if not children:
        return None
    family = {c["id"]: c for c in [parent, *children]}
    stopped = stopped_jobs(state)
    if record["job"] in stopped:
        return None
    choices, count = _history(db, record, context, stopped, family)
    if len(choices) > 1 or parent["id"] in choices:
        return None
    _, labels, why = _RULES[context["purpose"]]
    if count >= 2:
        candidate = family[next(iter(choices))]
        why = f"You chose this folder for {count} similar meetings."
    else:
        def category(child):
            name = _plain(child["drive_folder_path"][-1]["name"])
            return name.removeprefix(_plain(parent["name"]) + " ")
        inferred = [c for c in children if category(c) in labels]
        if len(inferred) != 1 or choices and inferred[0]["id"] not in choices:
            return None
        candidate = inferred[0]
    return {"id": candidate["id"], "name": candidate["name"], "reason": why}


def hint(state, job, record=None):
    """Resolve a hint only while the person opens a pending review. Fail quietly."""
    try:
        state = Path(state).absolute()
        path = state / "reviews.sqlite3"
        if path.is_symlink() or not path.is_file():
            return None
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.15)) as db:
            row = db.execute("SELECT record FROM routing_reviews WHERE job=?", (job,)).fetchone()
            if not row:
                return None
            current = json.loads(row[0])
            if current["job"] == job and (record is None or record["revision"] == current["revision"]):
                return _hint(db, state, current)
    except (sqlite3.Error, OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError):
        pass
    return None
