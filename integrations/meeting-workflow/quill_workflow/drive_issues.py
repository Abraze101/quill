"""Safe, bounded Drive messages. Remote prose and identifiers never reach the UI."""
from contextlib import contextmanager

OPERATIONS = {
    "get_profile": "Checking the signed-in account",
    "get_file_metadata": "Checking file ownership and access",
    "get_document": "Reading the Google Doc",
    "list_folder": "Checking folder contents",
    "search": "Finding the destination folder",
    "create_folder": "Creating the meeting folder",
    "upload_file": "Sending a recording",
    "import_document": "Creating the Google Doc",
    "copy_file": "Copying the notes template",
    "batch_update_document": "Writing the Google Doc",
    "update_file": "Moving a Drive item",
    "trash_file": "Moving the Processing Doc to Trash",
}
STAGES = {
    "processing_media": "Processing recording",
    "processing_notes": "Processing Doc",
    "archive": "Final recording",
    "publish": "Final notes",
    "prepare_media": "Private upload",
}
MESSAGES = {
    "signin": "Google needs a fresh sign-in. Reconnect the same Drive account and try again.",
    "account": "The connected account changed. Restore the original Drive connection before continuing.",
    "quota": "Drive storage is full. Free space in this account before trying again.",
    "busy": "Google temporarily limited requests. Wait a few minutes before trying again.",
    "offline": "The Drive connection was interrupted. Check your connection and try again.",
    "timeout": "Drive took too long to respond. Check your connection before trying again.",
    "access": "Google denied access. Check that the original account can open this item.",
    "missing": "The item is missing or inaccessible. Check Drive Trash and the original folder.",
    "privacy": "The owner or viewers differ from the approved list. Review access in Drive before continuing.",
    "changed": "A file or folder changed. Compare the saved meeting and its Drive location before continuing.",
    "extra": "The folder contains unexpected items. Check its contents before continuing.",
    "template": "The notes template changed. Check the approved Google Docs template before filing again.",
    "content": "The Google Doc differs from the filed notes. Compare both versions before continuing.",
    "media": "A recording did not match its saved checksum or size. Check the original and the Drive copy.",
    "ambiguous": "Ambiguous prior upload. Check the existing Drive copy before retrying.",
    "unconfirmed": "Google may have saved the change. Check the existing Drive folder before retrying. Do not upload another copy.",
    "confirm_copy": "Google did not confirm the Doc copy. Quill will check the private Notes folder before editing.",
    "approval": "Google needs confirmation. Check the Drive connection in Codex and try again.",
    "duplicates": "Multiple matching items exist. Check the existing Drive copies before continuing.",
    "protocol": "Google returned incomplete details. Verify the existing file in Drive before trying again.",
    "proof": "The filing record is incomplete or changed. Check the original meeting and the saved Drive copy.",
    "local": "The local files changed or are in use. Close active edits and check the recording folder.",
    "capture": "The transcript is missing a recording warning. Keep the original and review both tracks.",
    "partial": "The recording may be incomplete. Review both audio tracks before clearing local files.",
    "transcription": "Quill could not transcribe one audio track. Keep the original recording for recovery.",
    "unknown": "Google did not confirm this step. Check the connection and the existing Drive folder before trying again.",
}
REASONS = {
    "storageQuotaExceeded": "quota", "rateLimitExceeded": "busy", "userRateLimitExceeded": "busy",
    "dailyLimitExceeded": "busy", "backendError": "offline", "authError": "signin",
    "insufficientFilePermissions": "access", "appNotAuthorizedToFile": "access",
    "appNotAuthorizedToChild": "access", "notFound": "missing", "forbidden": "access",
}


def response_reason(value):
    """Accept known machine fields only. Never interpret Google file names or message content."""
    if not isinstance(value, dict):
        return None
    info = value.get("error", value)
    if not isinstance(info, dict):
        return None
    errors = info.get("errors")
    for row in [info] + (errors[:8] if isinstance(errors, list) else []):
        if isinstance(row, dict) and isinstance(row.get("reason"), str):
            key = REASONS.get(row["reason"])
            if key:
                return key
    status = info.get("code")
    if type(status) is int:
        return {401: "signin", 403: "access", 404: "missing", 408: "timeout", 429: "busy",
                500: "offline", 502: "offline", 503: "offline", 504: "timeout"}.get(status)


def tag(error, code=None, operation=None):
    if code in MESSAGES:
        error.drive_reason = code
    if operation in OPERATIONS:
        error.drive_operation = operation
    return error


def reason(error):
    """Translate old local validation failures without copying dynamic details."""
    if getattr(error, "outcome_unknown", False):
        return "unconfirmed"
    key = getattr(error, "drive_reason", None)
    if key in MESSAGES:
        return key
    if isinstance(error, TimeoutError) or type(error).__name__ == "DriveTimeoutError":
        return "timeout"
    if isinstance(error, ConnectionError) or type(error).__name__ == "DriveAuthRetryable":
        return "offline"
    if type(error).__name__ == "DriveAuthNeedsConfiguration":
        return "signin"
    message = str(error).casefold()
    for key, tokens in (
            ("ambiguous", ("ambiguous prior upload",)),
            ("unconfirmed", ("no saved drive id", "previous drive write", "no confirmed file", "unconfirmed write")),
            ("quota", ("storage is full",)),
            ("busy", ("temporarily limited", "rate limit")),
            ("timeout", ("timed out", "timeout")),
            ("approval", ("requires approval", "requires an approval")),
            ("signin", ("authorization expired", "reconnect", "sign in")),
            ("account", ("account changed", "account selection", "profile has changed", "drive connections", "drive destinations changed")),
            ("privacy", ("permission email", "owner-only", "viewers", "ownership", "owner changed", "privacy")),
            ("access", ("refused the upload", "denied access")),
            ("missing", ("unavailable item", "no longer exists")),
            ("duplicates", ("multiple matching", "multiple drive")),
            ("extra", ("unexpected files", "unexpected processing folder", "incomplete meeting folder")),
            ("content", ("copied meeting document changed", "edited document", "document content")),
            ("template", ("template",)),
            ("media", ("checksum", "media file changed", "size mismatch")),
            ("offline", ("interrupted", "connection lost", "closed before", "network")),
            ("proof", ("saved copies", "receipt", "journal", "saved state")),
            ("changed", ("changed", "moved", "item name", "no longer matches"))):
        if any(token in message for token in tokens):
            return key
    if type(error).__name__ == "DriveProtocolError":
        return "protocol"
    return "unknown"


def describe(error, context="Drive", *, retrying=False):
    operation = OPERATIONS.get(getattr(error, "drive_operation", None))
    parts = [context]
    if operation and operation != context:
        parts.append(operation)
    cause = reason(error)
    if cause == "unknown" and getattr(error, "drive_operation", None) == "get_document":
        parts.append("Google did not confirm the Doc read or return a reason. "
                     + ("Quill will use the same Doc." if retrying else
                        "Check the existing Doc and connection before retrying."))
    else:
        parts.append(MESSAGES[cause])
    result = " · ".join(parts)
    if retrying:
        result += " Quill will check again automatically."
    return result


def task_error(stage, error, *, retrying=False):
    if stage not in STAGES:
        return str(error)[:500]
    return describe(error, STAGES[stage], retrying=retrying)


@contextmanager
def check(context):
    """Explain a read-only verification failure without changing its error category."""
    try:
        yield
    except Exception as error:
        error.drive_check = context
        raise
