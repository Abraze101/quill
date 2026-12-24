# Two Drive accounts

New recordings can start uploading to a private **Processing** folder as soon as
capture finishes. Quill writes the notes and transcript into a Google Doc there
when notes are ready. Turn on only the outputs you want uploaded.

Open **Review meetings**, select a meeting, then **Choose folder**. You can
choose during transcription or come back later. Until you choose, no recording
or Doc goes to a shared folder. Anyone with administrative access to the work
account may still have access under that organization's policies.

| Choice | Result |
| --- | --- |
| A work folder | Quill checks every item, moves the original meeting folder and verifies the destination. File IDs and links stay the same. Files inherit the destination's approved access. |
| A primary account folder | Quill uploads another copy from the Mac using the primary account and its template. The work copy stays in Processing. Each account owns its own files. |
| No choice yet | The private upload can finish. Close the review and return when ready. |
| Stop filing | Stops further filing for this meeting. An upload already in progress may finish. Existing Drive files remain. |

Use the recorder's discard option before processing if the meeting should
never be uploaded. Deleting local files after processing leaves Drive copies in place.
Private coaching stays outside both sets of files.

## Clear a work copy after filing on the primary account

When both uploads are complete, open the saved meeting and expand
**More meeting actions**. Choose **Clear Processing copy**, check the meeting
title and confirm **Move Processing copy to Trash**. Cancel leaves both copies
in place. Quill never clears Processing automatically.

Quill checks both accounts, folder contents, recording checksums, Doc contents
and access against the saved receipts. The meeting list stays available during
these checks. Quill reads independent file metadata concurrently and checks
the destination again before writing. A missing file, unexpected viewer or
changed Doc stops cleanup. Check both locations and Trash if a check fails.
You can open the meeting again and choose **Review Processing cleanup** to
confirm an interrupted operation. Quill will check the saved progress first.

Clearing Processing leaves the filed copy and any Mac files alone. If the work
copy includes a Google Doc, it goes to Trash separately from the meeting folder because the
Doc and recording uploader use separate connections. To recover it, restore
both items from [Google Drive Trash](https://developers.google.com/workspace/drive/api/guides/delete)
and move the restored Doc from the work recording root back into the meeting's
**Notes** folder. Closing the review, retrying a job or switching workflow
versions does not restore items.

## Connect the accounts

This setup is for an existing single-account installation with reviewed companies,
native Google Doc templates and resumable media uploads. The native Settings
selector continues to show the primary account. Configure a pair through the
workflow command. Keep all connection files and plans in private local storage.

1. Connect both Google Drive accounts in Codex. Use `workflow.py drive-accounts`
   to check the two profiles. Keep the working primary connection intact.
2. Connect the work uploader with the same Google Desktop app and a separate
   private credentials file. Use `drive-auth.py --per-file --client CLIENT --credentials WORK_CREDENTIALS --account WORK_EMAIL`.
   The [Google per-file scope](https://developers.google.com/workspace/drive/api/guides/api-specific-auth)
   covers items the app creates or the user opens for it. A folder visible in
   the Codex connector alone may be invisible to the uploader.
3. Provision a private work root in My Drive, a private company parent and a
   private Processing child. Use folders accessible to the work uploader.
   Give each destination only the intended named viewers. Check parent access
   as well. The recording and filing workers never create permissions. The
   limited uploader creates folders and uploads media. The Drive connector
   creates the native Doc and moves the verified meeting folder by changing
   only its parent and name. The uploader may lack access to the Doc itself.
4. Prepare a private work copy of the approved blank template. Verify its
   placeholders and hash with the work connector. Keep the primary template
   and its ID unchanged.
5. Create a private JSON plan with mode `0600`. Replace the symbolic fields
   below with verified values. The example maps one complete work branch.
   At least one other company must remain on the primary account.

```json
{
  "enabled": true,
  "version": 1,
  "primary_label": "Personal",
  "secondary_label": "Work",
  "secondary_account": {
    "link_id": "WORK_LINK",
    "profile_id": "WORK_PROFILE",
    "email": "WORK_EMAIL",
    "meetings_root_id": "WORK_ROOT_ID",
    "verified_at": 1
  },
  "processing": {
    "parent_company": "company",
    "name": "Processing",
    "drive_folder_id": "PROCESSING_ID"
  },
  "folders": {
    "company": {"path": ["WORK_PARENT_ID"], "viewers": "private"},
    "company-sales": {"path": ["WORK_PARENT_ID", "WORK_SALES_ID"], "viewers": "same"}
  },
  "large_files": {
    "type": "google_drive_resumable",
    "credentials_file": "ABSOLUTE_WORK_CREDENTIALS_FILE"
  },
  "template_document_id": "WORK_TEMPLATE_ID",
  "template_sha256": "VERIFIED_SHA256"
}
```

Set `verified_at` to the actual verification time in Unix seconds. Use your
existing company keys and exact folder names. Each path starts below the
recordings root. The `same` rule requires the existing named viewers for that
company. The `private` rule requires only the owner.

Run `workflow.py drive-destinations --plan PLAN` to verify both Google
profiles, uploaders, templates, roots and folder access. The check writes
nothing to Drive or the queue. To save an initial pairing, repeat it with
`--save-revision REVISION` using the returned settings revision. An active
worker or a changed plan stops the save. Run `workflow.py drive-destinations`
to check the installed pair.

## Add a private folder on the work account

Use `additional_folders` in the private Drive plan when a destination exists
only on the work account. Create it under a private work parent with the work
uploader. Enter the exact leaf name, a unique company key and the new Drive
ID. For example, a plan with the parent `company` can include this field.

```json
"additional_folders": [
  {
    "id": "company-training",
    "parent_company": "company",
    "name": "Training",
    "drive_folder_id": "WORK_TRAINING_ID",
    "description": "Training sessions for new staff."
  }
]
```

Append entries in order. Keep the previous entries, viewers and connections
unchanged. Run `workflow.py drive-destinations` against a private copy of
the proposed settings first. The sidebar shows current folders. Each
meeting keeps the choices it had when it entered the queue. Quill rebuilds
the earlier plan from the live settings and requires its exact saved
revision before trusting a retry. Removing an entry can block older jobs.

## Refresh an older meeting that still needs a folder

Run `workflow.py drive-destinations` to check both accounts. For a held
meeting from before pairing, use its pending review revision and the settings
revision returned by that check.

```sh
workflow.py refresh-folder-choices JOB --revision REVIEW_REVISION --drive-revision SETTINGS_REVISION
```

Quill requires completed notes, a matching transcript and an untouched filing
queue. It checks the original folder list, viewer rules and private upload
preparation. A saved decision, completed upload or uncertain write stops the
refresh. If interrupted, rerun with the same two revisions and unchanged settings.

Reopen the meeting to choose a folder. A work choice starts a private work upload
and verifies the meeting before filing. A primary choice uses the original
reserved file IDs. Refreshing alone starts no transfers. The meeting keeps its
original local retention policy.

## Open historical copies

A verified migration can supply a private `drive-archive-links.json` in
workflow state. Pin the SHA-256 of its exact bytes in the workflow setting
`archive_links_sha256`. The map contains both root IDs and one entry per
completed job. Each entry binds the original route, recording and document
receipts to a reviewed destination and a one-to-one map of Drive IDs.
Mark unavailable file IDs explicitly. Match copies by ID and verify their
contents, parents, owners and sharing before pinning the map.

Some early filings saved JSON and Markdown before the meeting had a
Google Doc. If those exports are missing, verify that the original Notes
folder contains one matching native Doc. Compare its copy in the mapped
Notes folder for content, structure, ownership and access. Only then add
`notes_copy` to that filing's private entry with `source` and `target`
Doc IDs and their `source_parent` and `target_parent` folder IDs. Keep
the missing export IDs in `missing`. The new link cannot replace an
existing Doc receipt or change the original save status.

Review uses those IDs for the folder, notes and available recording tracks.
A missing map or changed receipt leaves the original review available.
The map grants no authority to share, retry, move or delete anything.
Original URLs still point to the original files. Keep those files wherever
existing links must continue working. To turn the display change off,
remove the pin while retaining the map for recovery.

## Keep finished meetings in Drive

This optional policy uses the two existing Drive connections. It applies to
new recordings only. After checking both accounts, put a `cloud_retention`
object in the workflow settings with `policy` set to `drive_then_trash_v1`
and `since` set to the activation time in Unix seconds. Use the actual
cutoff. A recording already in progress, a previously queued job or a retry
keeps its original policy.

1. Quill records and transcribes on the Mac. Transcription and the private
   upload can run while you decide where to file the meeting.
2. When you choose a folder, Quill files the meeting there. It waits for the
   complete recording, the approved folder, all six receipts, the local
   naming step and any pending edits or attendee lookups.
3. The account that owns the filed meeting stores a separate owner-only
   **Quill review data** folder under its recordings root. It holds a
   compressed, versioned `.quill` file with the structured transcript, notes,
   evidence, recording metadata and saved speaker corrections. Leave this
   folder private. It contains no recording tracks or coaching output.
4. Quill reads back the private file, validates its contents and permissions,
   and checks the final folder, recording checksums, Doc contents and viewers.
   It checks the Mac files again before moving the original, processing copy
   and review files together to **Mac Trash**. Nothing empties Trash.

**Open a meeting** to fetch its private data into memory. The list uses local
titles and filing records. Quill checks the account, root, private folder and
file before and after each download. It checks the file size and checksum
before displaying the content. The open request reuses three connections and
closes them when it finishes. If Drive drops a reused connection, Quill starts
the checks again once. Each new open fetches fresh data.
Offline, use the saved link when connectivity returns.
This Mac keeps the queue, account settings, approved choices, sharing decisions,
receipt metadata and the Drive file references. Protect these records. A new
installation cannot discover the private files on its own.

**Correct a speaker** to save a private revision. Refreshed notes use temporary
files while the Mac runs the notes worker. Older private versions can remain in
Drive. The filed Doc and the sharing preview keep the original wording. Private
coaching uses the selected transcript only when you request it. Sharing still
requires a separate approval.

**If a check fails**, read the step and reason in Review meetings. Quill keeps
the Mac files when it cannot verify the upload. For a recoverable error, use
**Retry cloud check** to repeat the checks without redoing the recording,
notes or filing. After an interrupted
Trash move, check the Recording tab and Mac Trash. The recovery folder contains
**Original**, **Processing** and **Review**. Copy out any files you need before
emptying Trash. Moving files out of Trash does not reset the queue or refile
the meeting. A Personal filing can still have a separate work copy in Processing.

**Audio gaps after filing.** The warning stays in the notes and transcript.
Once all six steps succeed and the filing receipts match, a measured gap
can stay out of Needs Attention. Each gap must last at most five seconds.
Together the gaps on both tracks must fit within ten seconds and 5% of the
shorter track. Quill checks that the recorder filled each gap with the
reported amount of silence. Larger gaps, missing evidence, capture errors
and filing problems still need review.

Quill keeps the local copy unless the stricter cleanup rule applies. Only
system audio gaps of up to 50 milliseconds each and 250 milliseconds total
can proceed to automatic cleanup, with uninterrupted microphone coverage.
Quill still verifies the files and access before moving anything to Mac
Trash. Previously reviewed recordings keep their original decisions.

If an audio interruption is the only remaining hold after filing, review the
recording and run `workflow.py keep-recovery-copy JOB` to check the original,
transcript and filing receipts. To keep the Mac copy, repeat the command with
`--revision REVISION` from that check. This resolves the cleanup warning for
that meeting. The transcript keeps its audio warning and automatic cleanup stays
blocked. Other failures still need review.

To use Mac Trash after reviewing an audio gap, run
`workflow.py verify-audio-cleanup JOB` for a preview. With explicit approval
for that meeting, repeat the command with `--trash-revision REVISION` from
the preview. Quill checks the recording, Doc, access and private review copy
before moving anything. Changed files or a failed check stop cleanup. The
audio warning stays in the transcript and notes.

To pause future cleanup, remove the `cloud_retention` object while the worker
is idle. Keep the current workflow and both Drive connections for meetings
already in Drive. Changing the cutoff skips unfinished checks tied to the old
cutoff. Reuse the same value if you intend to resume them.

## Recovery

Quill freezes the account map when the recording enters the queue. Old jobs
keep their original settings. A retry checks the same Google IDs and receipts.
An incomplete listing, an extra file, an edited Doc, an unexpected viewer or
a folder moved by another service can block filing. Inspect the saved copy
before retrying. Avoid moving or editing an active Processing folder.

If Google reports a temporary server error or timeout while reading a Doc,
Quill can reopen the reader once for that same Doc and account. A rejected
permission, a missing file or a rate limit stops this immediate retry.
This read recovery cannot create, edit or move a file.

If Google creates a Doc but the reply is lost, Quill checks the private
Processing folder on retry. Both folder IDs must match this meeting's
reservations. The Notes folder must contain exactly one private, untouched
copy of the approved template, created within three minutes of the request.
Quill checks the owner, title, parent, timestamps, content and revision before
editing that same Doc. If the evidence is missing or ambiguous, Quill stops.
It never repeats an uncertain copy request. This recovery applies only to
the private Processing step.

After a move into a shared folder, Drive can show the new location before
every child lists the approved viewers. Quill rechecks the destination and
the entire meeting up to twice. It never changes access. An unexpected viewer,
an incorrect role or a persistent mismatch stops verification.

Resuming a held filing preserves the cleanup policy and start date saved
when the recording first entered the queue. It cannot enroll a recording
that originally had no policy. For an older retry that lost both fields,
recovery requires a separate local record for that meeting. It must match
the original settings fingerprint and the completed filing receipts. The
date alone never qualifies a meeting. All file and access checks still run.

To pause enrollment for later recordings, set `drive_destinations.enabled` to
`false` while keeping the rest of the saved plan intact. Later meetings use
the original single-account setup. Existing paired meetings still require
both saved connections. Keep the paired workflow available until those jobs
finish. Restoring a previous workflow alone cannot undo a Drive move or remove
a personal copy.
