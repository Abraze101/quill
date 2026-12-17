"""Two Drive connections, one explicit destination for each new meeting.

The original account, company map and template stay available for frozen jobs.
Only a route receipt can bind its two waiting outputs to the additional account.
"""
import hashlib
import json
import re

from .drive_accounts import require_verified_account
from .pipeline import INBOX, NeedsConfiguration, WorkflowError, atomic_json, configured, route_settings
from .routing import RoutingError, _route, matches_destination, validate_companies

PRIMARY = "primary"
OTHER = "secondary"
ACTIVE = "drive_destinations"
STAGES = ("archive", "publish")
ERROR = "Drive destinations changed. Restore the saved connections before filing this meeting."


def _check(condition, message="Check both Google Drive connections and their folders."):
    if not condition:
        raise NeedsConfiguration(message)


def _label(value):
    _check(isinstance(value, str) and 1 <= len(value) <= 48 and value.strip() == value
           and value.isprintable() and not any(c in value for c in "/\\<>@"))
    return value


def _identity(account):
    return {k: account[k] for k in ("link_id", "profile_id", "email", "meetings_root_id")}


def _id(value):
    _check(isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{10,200}", value))
    return value


def _folders(config, choices):
    """Replace IDs only. Never let a second account redefine a company or its purpose."""
    _check(isinstance(choices, dict) and choices)
    companies = route_settings(config["route"])["companies"]
    _check(set(choices) < {c["id"] for c in companies},
           "Choose folders for each Drive account.")
    replacements, seen, roots = [], {}, {}
    existing = {p["drive_folder_id"] for c in companies for p in c.get("drive_folder_path", [c])}
    for c in companies:
        key = c["id"]
        parts = c.get("drive_folder_path", [c])
        # All choices below a named parent must use that same parent and account.
        old_root = parts[0]["drive_folder_id"]
        _check(roots.setdefault(old_root, key in choices) == (key in choices),
               "Choose one account for each complete folder tree.")
        if key not in choices:
            replacements.append(c)
            continue
        target = choices[key]
        _check(isinstance(target, dict) and set(target) == {"path", "viewers"}
               and target["viewers"] in ("private", "same"))
        ids = target["path"]
        _check(isinstance(ids, list) and len(ids) == len(parts))
        path = []
        for part, new_id in zip(parts, ids):
            old = part["drive_folder_id"]
            _check(_id(new_id) not in existing and seen.setdefault(old, new_id) == new_id)
            path.append({"name": part["name"], "drive_folder_id": new_id})
        c = dict(c, drive_folder_id=ids[-1])
        if len(path) > 1:
            c["drive_folder_path"] = path
        c.pop("previous_folder_names", None)
        if target["viewers"] == "private":
            c.pop("drive_reader_emails", None)
        replacements.append(c)
    _check(len(set(seen.values())) == len(seen))
    return validate_companies(replacements)


def _private_children(config, block, companies):
    """Add work-only choices without inventing folders in the original account."""
    entries = block.get("additional_folders", [])
    _check(isinstance(entries, list) and len(companies) + len(entries) <= 100)
    if not entries:
        return companies
    parents = {c["id"]: c for c in companies if c["id"] in block["folders"]
               and "drive_folder_path" not in c and not c.get("drive_reader_emails")}
    occupied = {part["drive_folder_id"] for company in route_settings(config["route"])["companies"]
                for part in company.get("drive_folder_path", [company])}
    names = {company["name"].casefold() for company in companies}
    choices = list(companies)
    for child in entries:
        _check(isinstance(child, dict)
               and set(child) == {"id", "parent_company", "name", "drive_folder_id", "description"}
               and child["id"] != "quill-processing" and child["parent_company"] in parents)
        parent = parents[child["parent_company"]]
        leaf = _label(child["name"])
        full = parent["name"] + " / " + leaf
        identity = _id(child["drive_folder_id"])
        _check(identity not in occupied and full.casefold() not in names and leaf not in (".", ".."))
        names.add(full.casefold())
        choices.append({"id": child["id"], "description": child["description"], "name": full,
                        "drive_folder_id": identity, "drive_folder_path": [
                            {"name": parent["name"], "drive_folder_id": parent["drive_folder_id"]},
                            {"name": leaf, "drive_folder_id": identity}]})
    return validate_companies(choices)


def _overlay(config, key):
    """Project the live config onto one account without mutating any existing settings."""
    from .drive_upload import NATIVE_TEMPLATE_FORMAT
    block = config.get(ACTIVE)
    _check(isinstance(block, dict) and set(block) <= {
        "version", "enabled", "primary_label", "secondary_label", "secondary_account",
        "folders", "template_document_id", "template_sha256", "large_files", "processing", "additional_folders"
    } and type(block.get("version")) is int and block["version"] == 1
        and type(block.get("enabled")) is bool)
    _check(key in (PRIMARY, OTHER))
    primary = require_verified_account(config)
    labels = {PRIMARY: _label(block.get("primary_label")), OTHER: _label(block.get("secondary_label"))}
    _check(labels[PRIMARY].casefold() != labels[OTHER].casefold())
    _check(isinstance(config.get("route"), dict))
    companies = _folders(config, block.get("folders"))
    primary_ids = {c["id"] for c in companies} - block["folders"].keys()
    companies = _private_children(config, block, companies)
    base = {stage: dict(config.get(stage, {})) for stage in STAGES}
    for stage, stage_settings in base.items():
        _check(stage_settings.get("type") == "codex_drive"
               and stage_settings.get("text_format") == NATIVE_TEMPLATE_FORMAT
               and configured(dict(stage_settings, enabled=True), stage))
        _check(not set(stage_settings).intersection({"drive_revision", "drive_key", "drive_processing"}))
    other = block.get("secondary_account")
    _check(isinstance(other, dict) and set(other) == set(_identity(primary)) | {"verified_at"})
    alternate = {stage: dict(v, account_link_id=other["link_id"], meetings_root_id=other["meetings_root_id"])
                 for stage, v in base.items()}
    alternate["publish"].update(template_document_id=block.get("template_document_id"),
                                template_sha256=block.get("template_sha256"))
    alternate["archive"].pop("large_files", None)
    if block.get("large_files") is not None:
        alternate["archive"]["large_files"] = block["large_files"]
    require_verified_account(dict(alternate, drive_account=other))
    _check(all(primary[x].casefold() != other[x].casefold() for x in _identity(primary)))
    _check(all(configured(dict(v, enabled=True), s) for s, v in alternate.items()))
    _check(alternate["publish"]["template_document_id"] != base["publish"]["template_document_id"])
    reserved = {primary["meetings_root_id"], other["meetings_root_id"],
                base["publish"]["template_document_id"], alternate["publish"]["template_document_id"]}
    _check(len(reserved) == 4)
    folders = {part["drive_folder_id"] for c in companies for part in c.get("drive_folder_path", [c])}
    _check(not reserved.intersection(folders))
    processing = block.get("processing")
    _check(alternate["archive"].get("large_files") and base["archive"].get("large_files")
           and alternate["archive"]["large_files"] != base["archive"]["large_files"],
           "Use separate verified recording connections for the two accounts.")
    _check(processing is not None, "Choose a private Processing folder for the work account.")
    _check(isinstance(processing, dict) and set(processing) == {"name", "drive_folder_id", "parent_company"}
           and _id(processing["drive_folder_id"]) not in reserved | folders
           and _label(processing["name"]) and processing["parent_company"] in block["folders"])
    parent = next(c for c in companies if c["id"] == processing["parent_company"])
    _check("drive_folder_path" not in parent and "drive_reader_emails" not in parent)
    name = parent["name"] + " / " + processing["name"]
    _check(all(c["name"].casefold() != name.casefold() for c in companies))
    processing = {"company_id": "quill-processing",
                  "company_name": parent["name"] + " / " + processing["name"],
                  "drive_folder_id": processing["drive_folder_id"], "drive_folder_path": [
                      {"name": parent["name"], "drive_folder_id": parent["drive_folder_id"]},
                      {"name": processing["name"], "drive_folder_id": processing["drive_folder_id"]}]}
    # No secrets, paths, profile addresses or folder viewer lists go to the routing adapter.
    assignments = {c["id"]: PRIMARY if c["id"] in primary_ids else OTHER for c in companies}
    fingerprint = {"version": 1, "accounts": [_identity(primary), _identity(other)], "labels": labels,
                   "processing": processing, "assignment": assignments,
                   "destinations": [_route([c], c["id"]) for c in companies],
                   "outputs": [{k: v.get(k) for k in ("template_document_id", "template_sha256",
                                     "text_format", "large_files")} for plans in (base, alternate)
                               for v in plans.values()]}
    digest = hashlib.sha256(json.dumps(fingerprint, sort_keys=True, allow_nan=False).encode()).hexdigest()
    targets = {s: {k: v[k] for k in ("account_link_id", "meetings_root_id", "template_document_id",
                                      "template_sha256", "large_files") if k in v}
               for s, v in alternate.items()}
    plan = {"revision": digest, "labels": labels, "assignment": assignments,
            "targets": targets, "processing": dict(processing)}
    routing = dict(config["route"], companies=companies, drive_plan=plan,
                   review_required=True, auto_file_explicit_companies=False)
    routing.pop("previous_drive_folder_names", None)
    selected = base if key == PRIMARY else alternate
    for settings in selected.values():
        settings.update(drive_revision=digest, drive_key=key, drive_processing=dict(processing))
    return dict(config, **selected, route=routing, drive_account=primary if key == PRIMARY else other)


def project(config, key=PRIMARY):
    try:
        return _overlay(config, key)
    except NeedsConfiguration:
        raise
    except (KeyError, ValueError, TypeError, AttributeError, RoutingError, WorkflowError) as error:
        raise NeedsConfiguration("Check both Google Drive connections and their folders.") from error


def new_job(config):
    block = config.get(ACTIVE)
    if ACTIVE not in config or isinstance(block, dict) and block.get("enabled") is False:
        return config
    return project(config)


def live(config, saved, route=None):
    """Revalidate only enrolled jobs. Older approvals always see the original map."""
    plan = saved.get("drive_plan", {})
    _check(isinstance(plan, dict), ERROR)
    revision = saved.get("drive_revision", plan.get("revision"))
    if revision is None:
        _check("drive_plan" not in saved and "drive_key" not in saved and "drive_processing" not in saved, ERROR)
        return config
    key = saved.get("drive_key", PRIMARY)
    current = project(config, key)
    expected = current["route"]["drive_plan"]
    # Append-only additions must not invalidate receipts or expand the choices
    # of an in-flight job. Rebuild the exact older plan from current bindings.
    # Never take account, template, viewer or processing values from the job.
    additions = config[ACTIVE].get("additional_folders", [])
    for end in reversed(range(len(additions))):
        if revision == expected["revision"]:
            break
        previous = dict(config[ACTIVE], additional_folders=additions[:end])
        current = project(dict(config, **{ACTIVE: previous}), key)
        expected = current["route"]["drive_plan"]
    _check(revision == expected["revision"] and (not plan or plan == expected), ERROR)
    if route is not None:
        company = next((c for c in current["route"]["companies"] if c["id"] == route.get("company_id")), None)
        _check(company and matches_destination(company, route)
               and expected["assignment"][company["id"]] == key, ERROR)
    return current


def bind_outputs(db, job, frozen, receipt):
    """Bind both untouched waiting stages in the same transaction as the approved route."""
    if "drive_plan" not in frozen:
        return
    plan = frozen["drive_plan"]
    route = receipt.get("route")
    _check(isinstance(route, dict) and route == _route(frozen["companies"], route.get("company_id")), ERROR)
    key = plan["assignment"].get(route["company_id"])
    _check(key in (PRIMARY, OTHER), ERROR)
    delayed = {}
    for stage in STAGES:
        row = db.execute("SELECT status,attempts,receipt,settings FROM tasks WHERE job=? AND stage=?",
                         (job, stage)).fetchone()
        _check(row and row[0] in ("held", "pending", "safety_held") and not row[1] and row[2] is None, ERROR)
        original = json.loads(row[3])
        _check(original.get("drive_revision") == plan["revision"] and original.get("drive_key") == PRIMARY, ERROR)
        updated = dict(original, drive_key=key)
        defer = updated.pop("prepare_after_choice", False)
        _check(type(defer) is bool, ERROR)
        if key == OTHER:
            updated.pop("large_files", None)
            updated.update(plan["targets"][stage])
        if defer:
            _check(row[0] == "pending" and updated.get("drive_processing") == plan["processing"]
                   and updated.get("requires_route") is True and configured(updated, stage)
                   and not {"cloud_retention", "cloud_since"}.intersection(updated), ERROR)
            delayed[stage] = updated
        changed = db.execute("UPDATE tasks SET settings=? WHERE job=? AND stage=? AND settings=? "
                             "AND status=? AND attempts=0 AND receipt IS NULL",
                             (json.dumps(updated, sort_keys=True), job, stage, row[3], row[0])).rowcount
        _check(changed == 1, ERROR)
    if delayed:
        # Only explicit, previously unfiled reviews can enter here. A
        # Personal choice reuses its original prepared upload. Only a Work
        # approval needs a fresh private tree, created in this transaction.
        _check(set(delayed) == set(STAGES) and not db.execute(
            "SELECT 1 FROM tasks WHERE job=? AND stage IN ('processing_media','processing_notes')",
            (job,)).fetchone(), ERROR)
        if key == OTHER:
            for name, output in INBOX.items():
                private = dict(delayed[output], requires_route=False)
                db.execute("INSERT INTO tasks(job,stage,status,settings) VALUES (?,?,'pending',?)",
                           (job, name, json.dumps(private, sort_keys=True)))


def verify_connections(config, state):
    """Check live profiles, uploaders, templates, and the exact audience of every new destination."""
    from .drive_accounts import _transport
    from .drive_files import WorkFiles
    from .drive_upload import DriveUploader, FOLDER_MIME, DOCUMENT_MIME, matches_native_template_hash
    from .google_drive_auth import GoogleDriveAuth
    from .native_template import TOKENS
    summary = {}
    for key in (OTHER, PRIMARY):
        view = project(config, key)
        account, route, publish = view["drive_account"], view["route"], view["publish"]
        plan = route["drive_plan"]
        link, root, owner = account["link_id"], account["meetings_root_id"], account["email"]
        from .drive_issues import check
        label = plan["labels"][key] + " Drive"
        with check(label + " · signed-in account"):
            transport = _transport(view, link_id=link)
            profile = transport.invoke("get_profile", {})
            _check(isinstance(profile, dict) and profile.get("id") == account["profile_id"]
                   and isinstance(profile.get("email"), str) and profile["email"].casefold() == owner.casefold(),
                   "The connected Drive profile has changed.")
        with check(label + " · recording uploader"):
            auth = GoogleDriveAuth(view["archive"]["large_files"]["credentials_file"])
            _check(auth.verify_owner()["email"].casefold() == owner.casefold(),
                   "Verify the upload connection for each account.")
        verifier = DriveUploader(state, transport.invoke, root, account_link_id=link, expected_owner=owner)
        if key == OTHER:
            verifier.work_files = WorkFiles(auth, owner, verifier.guard)
        verifier.read_session = getattr(transport, "stage_reads", None)
        with verifier.verification():
            with check(label + " · recording root"):
                root_item = verifier._folder_metadata(root)
                verifier._verify_access(root_item, owner, mime=FOLDER_MIME)
                _check(root in verifier._find("root", root_item["title"], True), "Verify the private recording root.")
            if key == OTHER:
                with check(label + " · Processing folder"):
                    verifier.verify_destination(plan["processing"], owner)
            choices = [c for c in route["companies"] if plan["assignment"][c["id"]] == key]
            for company in choices:
                with check(label + " · destination access"):
                    verifier.verify_destination(_route([company], company["id"]), owner)
            with check(label + " · notes template"):
                template = publish["template_document_id"]
                verifier._verify_access(verifier._metadata(template), owner, mime=DOCUMENT_MIME)
                doc = verifier._call("get_document", {"document_id": template})
                _check(doc.get("documentId") == template
                       and matches_native_template_hash(doc, publish["template_sha256"])
                       and all(json.dumps(doc).count(token) == 1 for token in TOKENS),
                       "Verify the blank Google Docs template for each account.")
        summary[key] = {"label": plan["labels"][key], "folders": len(choices)}
    return summary


def check_or_pair(config_path, state, *, plan_file=None, revision=None):
    """A read-only preflight by default. Save only a verified initial pairing."""
    from pathlib import Path
    from .drive_accounts import _snapshot, _locked, MAX_CONFIG_BYTES
    path, config, original = _snapshot(config_path)
    _check(revision is None or revision == original, "Settings changed. Refresh before connecting both Drives.")
    if plan_file is not None:
        file, block, checksum = _snapshot(plan_file)
        _check(not file.stat().st_mode & 0o077 and block.get("enabled") is True,
               "Use a private, enabled Drive connection plan.")
        _check(ACTIVE not in config or config[ACTIVE] == block,
               "A different pair of Drives is already connected. Keep existing meeting assignments intact.")
        config[ACTIVE] = block
    else:
        _check(revision is None, "Select a Drive connection plan to save.")
    _check(len(json.dumps(config, indent=2, ensure_ascii=False, allow_nan=False).encode()) + 1
           <= MAX_CONFIG_BYTES, "The combined Drive settings exceed the settings limit.")
    summary = verify_connections(config, state)
    _check(_snapshot(path)[2] == original, "Settings changed. Verify both Drives again.")
    if revision is not None:
        with _locked(Path(state).expanduser() / "worker.lock", "An upload is running. Let it finish before pairing."):
            with _locked(path.with_name(path.name + ".lock"), "Settings are being saved. Try again in a moment."):
                _check(_snapshot(file)[2] == checksum and _snapshot(path)[2] == original,
                       "The Drive settings changed during verification.")
                if ACTIVE not in _snapshot(path)[1]:
                    atomic_json(path, config)
    return {"verified": summary, "saved": revision is not None, "revision": _snapshot(path)[2]}
