# Meeting folders and review

Configure categories for the companies or projects you want to file under, with an
optional General category. Notes generation, category suggestions and Drive filing
start disabled until configured. Folder review is the default. The optional
explicit-company policy below lets a new meeting file automatically when its
transcript directly establishes the destination. [Notes sharing](notes-sharing.md)
with attendees requires separate approval after filing.

The completion worker can ask the authenticated Codex CLI to suggest a filing category for a completed meeting. Categories can represent companies or General. The model receives the transcript and configured category names, descriptions, and aliases. It does not receive Drive folder IDs. The worker resolves a category against a fixed folder list and saves a durable review. Quill only displays the pending count and opens the review page. Internal configuration and CLI fields retain their existing company names for compatibility.

With the standard Quill workflow, a finished recording can enter the Processing
Center while local transcription is running. Choose its destination then, while
notes are being written, or after the notes are ready. Open **Choose folder**,
hover over or expand a parent folder to see its children, select the destination,
and click **Use this folder**. Saving a choice stops an unfinished suggestion.
Quill checks the transcript and folder list before using that choice.

### Suggested subfolders

When the routing model identifies a company but leaves the subfolder open,
Quill can suggest one of its direct children. It looks for specific evidence
of sales discovery, client delivery, internal work, mentoring or a community
activity. For example, coaching your own team on its sales process belongs
under internal work. A session your team leads for mentees serves a different
purpose. The additional local rules currently recognize English phrases.

For new complete reviews, Quill can keep the purpose category, a matching
parent key if available and a Drive configuration fingerprint in the
existing private review. It never needs to reopen an older transcript to
learn a folder preference. Two consistent manual choices on distinct inputs
can suggest a custom subfolder. Conflicting choices, uncertain ownership,
partial recordings or a change to the folder map prevent that inference.
The comparison uses up to 60 recent manual approvals for the purpose and
configuration. Skipped, stopped and automatic decisions do not count.

The picker shows the suggestion and its reason. Choose a folder yourself
and click **Use this folder**. A suggestion cannot select a radio button,
approve a destination, change a viewer list or override an earlier choice.
The automatic filing policies below still use only the original routing
decision. Existing reviews without a purpose label remain unchanged.

### Partial recordings and uploads

If a track failed, the review names the missing side and shows any earlier
folder choice as a reminder. Read the available transcript, select a folder
and choose **File with partial transcript** to continue. This applies even
when automatic filing is enabled. A decision to stop filing stays in effect.
Quill keeps the Mac audio for recovery after filing a partial transcript.

When direct recording uploads are enabled for the combined notes-and-transcript
format, Quill starts the large media transfers independently of transcription,
notes, and folder review. Google receives the bytes in private resumable sessions.
Quill completes and files the recording after it has the meeting title and an
approved destination. **Keep local** stops further transfer and leaves the
meeting outside Drive folders. [Drive filing](codex-drive.md)

For a new installation, add a `route` object to `~/.config/quill/workflow.json` after supplying real folder IDs. This example leaves routing disabled:

```json
{
  "route": {
    "enabled": false,
    "review_required": true,
    "auto_file_explicit_companies": false,
    "companies": [
      {
        "id": "example-company",
        "name": "Example company",
        "drive_folder_id": "REPLACE_WITH_REAL_FOLDER_ID",
        "description": "Describe the work owned by this company.",
        "aliases": []
      }
    ],
    "command": [
      "/usr/bin/python3",
      "/absolute/path/to/quill/integrations/meeting-workflow/quill_workflow/codex_routing.py",
      "--input", "{input}", "--companies", "{companies}",
      "--output", "{output}",
      "--codex", "/Applications/Codex.app/Contents/Resources/codex",
      "--timeout", "900"
    ],
    "timeout_seconds": 960
  }
}
```

Both notes and route must be enabled for new jobs to reach a routing decision. Start with `review_required: true`. A company mentioned as a customer, competitor, or example is insufficient ownership evidence. Missing descriptions require explicit company ownership in the transcript. Unclear and multi-company meetings wait for a choice even if automatic approval is later enabled.

## Company subfolders

Use one private master folder, such as `Quill Recordings`, with each company and
General directly beneath it. Set both Drive outputs' `meetings_root_id` to that
master folder. Subfolders are optional destinations that you define per company.
Keep the existing company entry for calls whose subtype is unclear and for jobs
already queued against that destination.

For a subfolder, add an entry such as this to `route.companies`:

```json
{
  "id": "example-company-sales",
  "name": "Example company / Sales Meetings",
  "drive_folder_id": "REPLACE_WITH_SALES_FOLDER_ID",
  "description": "Sales calls with this company's prospects or clients.",
  "aliases": ["Example company sales meetings"],
  "drive_folder_path": [
    {
      "name": "Example company",
      "drive_folder_id": "REPLACE_WITH_COMPANY_FOLDER_ID"
    },
    {
      "name": "Sales Meetings",
      "drive_folder_id": "REPLACE_WITH_SALES_FOLDER_ID"
    }
  ]
}
```

The path contains two to eight folders, starting with the company and ending at
the destination. Omit the master folder. Names must match Drive exactly; the
entry's name joins them with ` / `, and its folder ID matches the final path ID.
The connected account must own each folder. Each path entry must sit directly
under the preceding folder. Account setup and uploads verify the full chain.

By default, only the owner can access filed meetings. To use an existing subfolder
with named viewers, add `"drive_reader_emails": ["viewer@example.com"]` to that
subfolder’s route entry. List every existing viewer. Drive gives those viewers
read access to recordings, notes and transcripts filed there. The master folder
and the ancestors above the shared subfolder must still be private. A change to
the path, viewer list or access roles stops filing for review.

Use aliases specific to the subfolder. A generic company mention does not establish
whether a call belongs in Sales Meetings or Internal Meetings. Under the explicit
filing policy below, a statement such as “Please file this meeting under Example
company sales meetings” can establish the specific destination. Contextual guesses
and aliases shared by multiple destinations stay in review.

Adding a subfolder affects newly queued meetings. It does not move existing Drive
files or change older jobs, choices, upload journals or receipts. The complete
path is frozen with each new job and bound to its approval and upload identity.
The model receives destination labels, descriptions and aliases. Folder IDs stay local.

After renaming a destination in Drive, update its label and final path component in
`route.companies`. Record the previous leaf name under its verified folder ID in
`route.previous_drive_folder_names`, for example
`{"EXISTING_SALES_FOLDER_ID": ["Sales Meetings"]}`. Quill checks the current name
in Drive and requires the same folder ID, ancestors, owner and viewers. Existing
approvals and upload receipts retain the name the user originally approved.

To update an undecided meeting's picker, run
`workflow.py refresh-folder-choices JOB --revision REVISION` with its current
review revision. This explicitly refreshes a held routing task and its review
after checking the transcript and the existing destinations. Reload Meeting
Review to choose from the revised list. If interrupted, repeat the command with
the original revision. Recovery finishes the saved refresh when the current
configuration still supports those choices. Otherwise it restores the original
choices for a new review.

## Filing policy and review

Quill asks you to choose any folder with named viewers. This also applies
to older setups with automatic filing enabled. A spoken request can suggest
a shared folder. Select it in **Review meetings** to confirm the choice.
The update preserves your existing decisions, including choices you made
during processing.

To file clear company meetings automatically, set `auto_file_explicit_companies: true` and keep `review_required: true`. New Codex suggestions include a verbatim transcript segment identifying ownership or an explicit filing request. The worker requires high confidence, one allowed company, an exact full-segment quote, and affirmative wording such as “This meeting is for Example company” or “Please file this meeting under Example company.” Configured aliases resolve only to their existing category. The model never chooses a Drive folder ID.

Each company can have an optional `aliases` list for spelling variants found in
transcripts. For example, a fictional company named `Acme Studio` might configure
`"aliases": ["Ackme Studio"]`. There are no built-in company aliases. Supply at most
20 names per company, each one to 200 characters before and after case folding,
with no surrounding whitespace or control characters. Matching ignores case.
Repeated aliases and aliases equal to the company's name are normalized away.
An omitted or empty list preserves the
existing map format. If an alias matches more than one category, the meeting stays
in review.

The worker checks the surrounding segments and competing ownership statements. Negations, hypothetical or quoted speech, customer/vendor references, model-directed instructions, ambiguous names, and unsupported phrasing stay in review. General also stays in review. A high-confidence contextual guess alone cannot bypass review in this mode. The saved decision retains the exact supporting quote and marks its source as `automatic_explicit`. This policy is intentionally conservative: a clear meeting may still need a folder choice when its transcript lacks a supported direct statement.

The setting is frozen when a meeting enters the queue. Enabling it affects future jobs. Existing reviews and prior choices stay in place. Schema-version-1 suggestions remain valid for review. With explicit-company mode off, the older `review_required: false` policy still allows high-confidence suggestions to file automatically to private folders. With explicit-company mode on, Quill also checks the quoted evidence. Both modes require a choice for folders with configured viewers. Attendee sharing still requires a separate approval.

An optional entry with `id: "general"` and `name: "General"` supports personal, learning, networking and broader planning meetings that do not belong to one company. Give it its own Drive folder ID and a description of that scope. Codex requires transcript evidence for the broader purpose. It must still abstain when context is missing or ownership is unclear; General is not an automatic fallback. A company that clearly owns the work takes precedence. General uses the same meeting subfolders, notes/transcript document, recording archive and approval flow as the company folders.

Quill binds each decision to the transcript bytes, folder map and review revision.
New categories and aliases appear on newly queued jobs and on undecided reviews
explicitly refreshed with the command above. Renaming a registered leaf preserves
an existing approval only when its destination and access still match. Changing
the transcript, removing an approved destination or changing its permissions
requires another review. Upload adapters verify Drive access and completed uploads.

Add the optional menu command to Quill's `config.json`:

```json
{
  "meeting_review": [
    "/usr/bin/python3",
    "/absolute/path/to/quill/integrations/meeting-workflow/workflow.py",
    "review"
  ]
}
```

The worker uses `~/.local/state/quill/workflow` by default. Custom state/config paths must also be passed to the review command. Quill can read alternate locations through `completion_status_file` and `workflow_config_file`. `status.json` includes `pending_reviews`; it contains counts rather than meeting text.

If the folder suggestion fails, the meeting appears in **Review meetings** for a manual choice. Select its destination or choose **Keep local**. Quill reuses the completed notes and any prepared recording upload when filing resumes.

**Review meetings…** opens a temporary local browser page. Select a meeting from the list to read its formatted notes in the center and see its current status and available actions in the right pane. Folder reviews offer the suggested folder, **Use this folder**, and **Keep local**. The same screen includes processing retries and a separate [notes-only sharing review](notes-sharing.md) for completed native Google Docs.

**Delete local meeting…** opens a separate confirmation for the entire local meeting folder: audio, optional video, transcript and notes. It also works for accidental or empty recordings before notes are ready, including pending or failed processing. Confirming stops further work for that meeting and moves its folder and queued copies to macOS Trash. If processing is running, **Stopping processing…** stays visible until its files are closed; removal then finishes automatically. Other meetings continue normally. Active recording must be stopped first. Older recordings without Quill’s processing lease marker wait for a requested transcript; unsupported files show a reason instead of offering deletion.

A durable deletion record stops further processing, retries and sharing for every queue job tied to that recording. Existing Drive files, shared copies and permissions stay unchanged. Original task receipts, upload journals and removal receipts remain available for audit, including any cloud operation whose result was uncertain when stopped. Restoring files from Trash does not re-enable processing. If a Trash move stops partway through, the meeting shows **Removal needs attention** and offers **Retry local removal…**; the files remain recoverable and processing stays stopped. Recovery wrappers in Trash are named `Quill - Recording - …` or `Quill - Processing copies - …` and contain the original named folders.

Closing the page preserves pending reviews. The page expires after 30 minutes and can be opened again. It binds only to loopback, uses an unpredictable URL, escapes meeting content, and checks form origin and review revision. Filed items inherit the chosen folder’s access. Attendee sharing requires approval of the notes-only copy and its recipients.

The page uses `Referrer-Policy: strict-origin` so native form submissions retain their local `Origin` while excluding the token path from referrers. The former `no-referrer` policy made Chrome send `Origin: null`, so legitimate choices were rejected. A Chrome test reproduced that rejection and verified saving after the fix. Exact Host/Origin checks still reject missing, null, foreign, or duplicate origins.

An approved choice resumes only its routing stage when routing is enabled. It never releases previously held archive, notes, or publish stages. Approval and worker-start retries are idempotent, including approval arriving while a worker is saving the review hold. Disabling a stage preserves its hold until an explicit release. A worker waiting on review exits instead of polling indefinitely.

An approved meeting with waiting work can show a separate **Resume waiting work**
button. It lists the eligible stages for that meeting. Clicking it releases only
the displayed held/failed stages that are still enabled and configured. Settings
changes can narrow the action; enabling another stage after the page loads cannot
expand it. The worker rechecks the exact company approval, frozen company map,
transcript, and saved notes/source consistency before resuming. Other meetings and
their holds are unchanged. Repeating the action after a worker-launch failure
wakes already-pending work without resetting its saved settings, attempts or backoff.
Ordinary folder approval and the Settings toggles do not perform this explicit release.

If a selected job was queued without its transcript, the explicit repair is
`workflow.py attach-transcript JOB /original/job/session/transcript.json`, followed
by `workflow.py release JOB notes` when notes are configured and enabled. Attachment
accepts only that job's original session transcript after verifying the recording
hashes; it does not release a stage. The second command releases only that job's
notes. A routed job can then use folder review and Resume for its remaining held
stages. This does not add routing to older three-stage jobs or release other jobs.

The CLI also provides `reviews`, `choose-company JOB COMPANY --revision REVISION`, and `keep-local JOB --revision REVISION`. The `review --no-open --print-url` mode prints the private local address for a controlled browser handoff. Do not publish that temporary address.

## Disposable UI preview

From the repository root, run:

```sh
python3 scripts/preview-review-ui.py
```

Open the printed local URL, or add `--open` to open it in your browser. The preview contains fictional meetings with folder reviews, processing states, calendar suggestions, sharing reviews and local deletion confirmation. Every action is simulated; it starts no worker, invokes no Codex process, makes no cloud requests and sends no invitations. Use only `example.com` recipient addresses.

Press Ctrl+C to stop the preview and remove its temporary files. It also closes after 30 minutes; `--timeout SECONDS` changes that limit. Restarting resets all sample meetings.

## Verification scope

Automated tests cover routing and pipeline behavior, saved policies, aliases,
conflicting companies, negation and quoted speech. Synthetic transcripts through
the Codex runner have exercised both a direct ownership statement eligible for
automatic filing and mixed ownership that remains pending. These checks do not
establish how the model will classify every real transcript; review remains the
default.

[Call Summary with Codex](codex-notes.md) · [Google Drive filing](codex-drive.md) · [Notes sharing](notes-sharing.md) · [Recording integration](meeting-workflow.md)
