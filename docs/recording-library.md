# Recording Library

Choose **Review meetings** in the menu bar. **Recent** lists the meetings this
Mac knows about, newest first. Quill reads local labels and receipts for the
list. Selecting a meeting opens its details. A Drive-only meeting needs an
internet connection for that step.

## Find a meeting

- **Needs a folder** includes meetings you can route while processing continues.
  **Choose folder** opens the existing approval page for that meeting.
- **Needs attention** includes partial transcripts and failed processing.
  Open **Review issue** or **Processing Center** to inspect the problem.
- **On This Mac** filters the list to recordings with a local channel.
  Create collections and use **Select** to assign recordings. Collections
  store labels and references on the Mac. Changing one leaves the recording
  files, Drive folders and permissions alone.
- **Local folders** at the bottom of Recent and On This Mac groups finished
  folders without a meeting in the index. Expand it to see the recording
  controls for a folder. If Quill cannot verify the folder, it keeps the files
  in place and explains why removal is unavailable. Active processing and
  interrupted removals stay visible in the main list.
- Expand a Drive to check its folders. Open a folder to check its children.
  **Refresh Library** checks the open branch again. A path beside **Filed to**
  comes from a saved receipt. The time beside a Drive folder shows when Quill
  last checked that branch.

The two Drives can have folders with the same name. Quill uses the account and
folder ID to match a recording. An original in Processing and its filed copy
share one Recent row. On a fresh Mac with the accounts configured, you can
browse Drive folders and open accessible recordings and documents in Drive.
Recent and in-app transcripts depend on this Mac's records. A matching title
alone cannot reconstruct them.

## Search across transcripts

Choose **Search transcripts** or press **Command-Shift-F**. Enter words or a
speaker name and press Return. Choose all meetings, transcripts available
on this Mac, or meetings filed in one connected Drive. The ordinary **Find
a meeting** field still filters the current list without opening transcripts.

Results group matching lines by meeting and show up to three examples.
Open a result to see the matching line and use the arrows beside the search
field to see the rest. Quill positions the player on the matching channel
when available. Press Play to listen. A partial transcript can only return
words Quill captured.

Quill searches the text and displayed speaker names, including corrections.
Search ignores capitalization, accents and most punctuation. It can match
a phrase split across two consecutive lines from the same speaker and
channel with a gap of up to 1.5 seconds. Notes and private coaching stay
outside the search.

Results appear as each check finishes. Quill searches this Mac while it
checks up to two Drive-only meetings at once. Each check uses the meeting’s
verified account. Local matches stay above Drive matches, with the most
recent meetings first in each group. **Stop** keeps results already shown.
Unavailable meetings are counted separately. Refresh the Library and search
again after reconnecting or editing a transcript. Quill reads matching text
on demand and keeps no transcript search index on disk. Searching never
downloads audio. Only meetings known to this Mac can appear in results.

## Read and play

**Notes** shows the meeting summary and available evidence. **Actions** separates
commitments and suggestions. Select a cited statement to see the transcript.
Use **Edit speakers** for corrections. When you return to the Library, Quill
refreshes your selection. Private coaching stays in its own review.

Choose **Transcript** and select a playable line to hear that channel. Quill
adjusts the time for the microphone or system track's start. Switch channels
in the player. Playback uses one track at a time. With no matching audio,
the transcript stays readable.

For a verified Drive-only meeting, select **Play** or a transcript line to
stream that part of a microphone or system recording. Quill requests a short
section first and buffers ahead during playback. Jumping to another time
requests that part directly. Opening notes, reading the transcript and
moving the slider while paused fetch no audio. Pausing, changing tracks or
leaving the meeting cancels the stream. A slow connection can pause playback
while Quill checks the next section.

Quill streams uncompressed PCM in CAF and WAV files up to 64 GiB. Each read
checks the local filing receipt, the approved Drive path, owner, viewers and
file identity. Quill compares the SHA-256 checksum supplied by Drive with the
receipt, verifies the exact range over HTTPS and checks again for changes
before playing it. The checksum covers the complete file. Individual sections
do not have separate hashes. Streamed audio stays in memory.

Very short clips (up to 256 KiB) and M4A tracks use full-file verification
with temporary storage. For a legacy format that needs the whole track,
Quill may ask you to press Play again. Full downloads are limited to 512 MiB.
Use **Recording files** for older copies without a verified receipt and
files the browser cannot play.

The default 30-minute review session can finish an active stream. After
30 minutes the session closes within a minute of the last verified section,
with a maximum session length of 24 hours. An explicit `--timeout` always
ends the session at the chosen time.

Press **/** to find a meeting. Use the arrow keys to move through results
and Return to open one. Press **Command-F** in an open meeting to search
its transcript. Return and Shift-Return move between matches. A transcript
export includes the full transcript and its warnings. Exporting creates a
separate local file.

## Processing Center and fallback

Open **Settings → Review processing…** to go straight to the Processing
Center. **Review meetings…** in the feather menu still opens Recent.
Both commands use the same local review session.

If the feather stops responding, open Quill from Applications and choose
**Settings → Diagnostics → Restore menu bar icon**. This reconnects the
menu without restarting Quill or changing a recording. Quill also
reconnects after wake or a display change once the menu is closed.

**Review meeting** opens the selected meeting in Processing Center. Filing,
sharing, retry, removal and coaching still use their existing confirmation
pages. The Library cannot approve a Drive change. Closing the window keeps
pending decisions intact.

Keep the `library/` directory alongside `workflow.py` and `quill_workflow/`
when packaging the workflow. If the Library assets or its local server are
unavailable, the review command opens Processing Center. To start only
Processing Center, use `python3 integrations/meeting-workflow/workflow.py review --classic`.
