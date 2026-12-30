# Mac WeChat conversation refresh

Documentation version: `v1.9.3-codex.0`

Local resources shows Refresh chat history immediately before Share on a private
or group conversation when local, owner-private database-key metadata matches its
verified native account. It does not expose the action for official accounts,
unclassified conversations, unconfigured accounts or nonlocal requests.

When live capture can verify a conversation, Refresh syncs recent messages and
recalls first. The current transcript stays readable while the next view is
verified. A source change can trigger one read retry without a second refresh.
The latest page follows the refreshed conversation. Earlier pages,
searches and message links retain their position. Full verification continues
in Cache tasks. Its result is reported separately without moving the reader.

Every click requests a fresh live read, even when a previous verification is
still running. Full checks for the same account or conversation share a queued
or running job. The service accepts up to 32 jobs, including the active one.
Queued jobs start in submission order and read the latest archive before comparing
or saving changes. Account refreshes and conversations without a verified live
read keep the progress card open through full verification.

A successful refresh with unresolved coverage uses the result title `Chat history
refresh completed with gaps` (or the account equivalent). It remains distinct from
a failed or interrupted job. `conflicts` counts conflicting source records encountered
during this comparison; `known_conflicts` counts those whose exact gap was already
recorded. Their difference is newly recorded conflicts, not lost or overwritten
messages. Replaying the same source keeps saved messages and gap identities intact.
Older receipts without `known_conflicts` retain an unspecified conflict breakdown.
Missing-key counts refer to additional account sources; they do not prove that each
unread source contains the selected conversation. Repeating a refresh with unchanged
sources and verification inputs does not resolve these gaps.

## Existing local configuration

The feature consumes the existing key registry under
`~/Library/Application Support/agenticContext/WeChat Recovery/Keys/`, using
`macos-*/verified-db-keys*.jsonl`. Key files must be resident, bounded, owner-only
regular files without symlink indirection. Native sources remain under the standard
Mac WeChat container's `xwechat_files` directory. Eligibility reads metadata only;
clicking Refresh opens the configured source for a manual comparison. An account
explicitly enabled for local live capture can also be read by the background monitor.

There is no browser key-capture, process-injection or key-entry flow. Keys, source paths
and plaintext are never included in public refresh status. The
conversation action accepts a canonical session ID. The account action accepts
the verified account selected in Local resources.
POST and status responses are private and noncacheable, behind the application's
existing access and origin checks and an additional loopback requirement.

## Live capture on macOS

The serving process starts one vnode listener per account listed in the owner-private
`local_store/messaging/wechat/live_accounts.json` JSON array. Use the native account
ID for each entry. The setting takes effect at service startup. Existing verified
keys and a verified archive partition are required. The worker opens local files
read-only. No WeChat process or network connection is involved.

At the first start, the reader validates the current committed WAL boundary and
indexes table routing. A write to a watched shard wakes its reader. It checks
committed WAL frames in order, projects changed rows and persists each commit
with its cursor in the private `local_store/messaging/wechat_live/capture.sqlite3`.
A later recall can therefore coexist with a previously captured body. Duplicate
wakes and replay reuse the saved events. Closing the browser leaves capture active.

The green dot reports that the selected account's listener caught up with its
known local files at the last check. An active write can briefly put the listener
back in the catching-up state. The tooltip and assistive description report its
state. Reduced Motion shows a steady dot. The list totals follow the verified
archive snapshot.

An open conversation keeps its reading position. While the saved view is available,
an unfiltered conversation checks for changes to its own live records, including
recalls. The Refresh chat history tooltip and accessible description indicate
when the conversation has updates. A captured recall can link to an earlier
readable original even when the message count stays the same. The transcript
labels the verified original `Recalled` beside the sender's name. System notices
keep their original wording.

On a manual refresh the listener checks every configured message shard, including
quiet shards. It verifies the conversation binding, source coverage and committed
cursors through a separate connection to the current capture database. A missing
shard, an uncertain boundary, a new gap or a timeout prevents incremental success.
The green dot alone never authorizes a shortcut.

An incremental HTTP 202 response has `state: "succeeded"`, `incremental: true`
and a `background_status_url`. Success covers the live read only. The URL tracks
the full check and its durable receipt, including any partial or failed result.
The foreground can wait up to one second for an active group's roster snapshot.
An ordinary HTTP 202 response with `status_url` tracks a foreground full check.

For an unfiltered last page, the reader can reuse a verified archive count
and a bounded set of ordering keys. Each read recomputes the visible live
window, including typed overlap with the archive. A changed archive, projection
or set of hidden recall notices invalidates the saved window. A new page still
reads its message bodies from the full timeline. Search and unverified sources
do not use this optimization.

For a single verified conversation, the reader can also reuse the selected
supplemental message IDs and retained count. It checks the source identities
and projection before reuse and checks the sources again after reading. These
bounded caches hold no message bodies.

The full check reads the selected conversation across its sources, retries a
changing shard independently, recalculates the affected conversation summary
and verifies the entire recovery bank on publication. This can take several
minutes even when the listener is current. The live store retains captured
originals and recall events independently of that publication.

For large recovery banks the refresh verifies a private clone sequentially
against the frozen original before updating it. The closed candidate's full
SQLite integrity check can run alongside its ordered payload and provenance
checks. If workers are unavailable, the same checks run serially. Publication
requires all checks to pass against the same candidate and source identities.
The signed proof can then serve subsequent reads of that exact published bank.
While the writer validates a candidate, readers can continue using the previous
verified bank. Readers of the newly published file share its final verification.
If the bank or history file is replaced during a read, the reader can retry
once against the new generation.

## Reading recall coverage

In Local resources, select a WeChat account and expand **​Live recalls​** above
the conversation list. The panel refreshes once a minute while visible. It counts
recognized Live notices for that account across all chats, independently of the
current search. The local, noncacheable `/api/browser/wechat/live/recalls` endpoint
returns aggregate counts and coverage times only. An account without a capture
checkpoint has no summary.

Each notice contributes to one category. Matches include text, replies and cards
with content, readable original files, native containers and image references.
An image reference alone does not establish that its file survived. Other
placeholders and notices without a unique original remain separate. Imported
records are excluded from these totals. A conversation can still show additional
matches through verified archive evidence.

The green dot describes the last listener check. **​Possible gaps​** describes
historical coverage. The monitor records each distinct uncertain checkpoint
with the time it detected the condition. Older stores contribute their last
known gap per shard without an invented time. WAL rotation, unreadable pages
or a stopped machine can interrupt observation. Multiple checkpoints can belong
to one interruption. Neither the number of interruptions nor the number of
missing messages can be inferred from this count.

The transcript and notice history resolve explicit targets across the visible
archive and Live records for the same verified account and conversation. If the
same row was replaced, the reader can preserve its previous committed version
when continuity, routing, local ID, server ID and timestamp agree. It never
uses an uncommitted page as an original. Conflicting targets or file identifiers
prevent an ambiguous match. Duplicate or invalid XML identifiers cannot trigger
same-row inference.

Quoted and forwarded records accept bounded XML wrappers and explicit line
breaks in display fields. The reader keeps separate speakers and source paths
and indicates omitted items when the saved record provides a count. Existing
Live cards can display scoped labels already in the database. Parser changes
do not rewrite past bodies or recreate discarded fields.

## Local media retention

For an enabled Live account, a background worker stages eligible images, videos,
stickers, voice messages and ordinary files from verified local sources. It never fetches remote
attachments. The owner-private directory is
`local_store/messaging/wechat_live/originals/`, separate from the native files.
The rolling window is 10 minutes with a 1 GiB staging cap per account, a 512 MiB
per-file cap and a 512 MiB free-space reserve. Expiration pauses while the monitor
catches up. A matched pending copy is protected until publication can succeed.
The staging cap does not limit the total size of permanently retained files.

The worker retries late files and accepts a missing locator from a verified
replay of the same event. It never edits the observed message. A
unique Live recall match promotes the copy. The reader distinguishes verified
file formats with matching checksums from opaque native `.dat` containers that
may require WeChat. The Finder action checks the saved file's SHA-256 digest
and event binding again before revealing it. Thumbnails and ambiguous candidates
do not qualify. Files removed before capture may be unavailable permanently.

Voice messages (type 34) can use a checksum-matched SILK or AMR file in the
conversation's monthly `VoiceTemp` folder. An independent reader can also match
committed `VoiceInfo` rows from already configured `media_N.db` shards. It checks
the account directory, conversation, server ID, local row ID, timestamp, data slot,
known length and any declared checksum. It rejects conflicting rows. This path
supports messages without an XML digest and does not block ordinary file staging.
The reader preserves original bytes without playing or transcoding them. Missing
media configuration leaves the file cache available. It never tries message
database credentials on media databases.

Ordinary attachments require a type 49, subtype 6 message and a direct file
checksum. The reader checks the dated account folder and the peer's `FileTemp`
folder. A size match permits a renamed file to be examined. Only a content
match permits retention. An unrecognized extension becomes `.bin`. A title
alone can still count as a card without a saved original.

For a targeted historical review, `wechat_live_recovery.recover_media_locators`
previews matches by default. An explicit `apply=True` adds locator evidence
for uniquely paired messages. `through_sequence` bounds the notice cohort.
Only committed rows with the same account, conversation, sender, native type
and exact raw payload SHA-256 qualify. A snapshot with a stale or preallocated
tail supplies positive matches only. The evidence records the witness shard,
snapshot, row and tail status separately from the original observation. The
normal recall sweep can then retain any surviving bytes. A locator on its own
does not count as a saved file.

## First-use key setup guide

On the local macOS WeChat page, `Set up WeChat keys` opens a centered, dismissible
frosted-glass dialog. A missing key configuration opens it once for each selected
account in that browser. The overview only opens it automatically when none of its
known native accounts has configured message keys. Unreadable metadata is reported
as unavailable rather than as a first-use setup. Existing configured accounts keep
the manual entrypoint without an automatic interruption.
While a saved view is loading on macOS, the page reserves the entrypoint's space.
The guide becomes available after the view loads and its account can be selected.

The account step looks for a single matching local directory with resident message
databases. The directory match establishes local availability, without proving the
current WeChat login or authorization to read the database. Once the account step
passes, the key step checks for saved keys. Users who already have a key can copy
the account-specific Terminal import command. The import verifies database pages
before saving derived keys. The guide exposes a finish step only when the key
check returns configured for the selected account. First-time key acquisition is
unavailable in the guide.

Close, `Not now`, and Escape exit without starting a refresh or changing any source.
The native dialog owns keyboard containment and restores focus to its opener or
the requested account picker. Only
an account-scoped seen flag is stored in browser storage, with a session fallback
when persistent storage is blocked. The entrypoint reopens the guide at any time.

`GET /api/browser/wechat/key-setup` is a same-origin, loopback-only, noncacheable
metadata check. It verifies an explicitly selected account against the canonical
archive. The default check returns only `status` and `account_id`. The
`check=source` mode also returns the matched directory basename when the match is
unique. It reads directory and file metadata. Registry failures remain generic.
A configured status only establishes that key records are present. `Return to
chats` reloads the current view. An explicit normal refresh authenticates the
current sources. Closing the guide aborts an in-flight check and discards its
late response.

Synthetic coverage lives in `tests/test_wechat_key_guide.py` and
`tests/test_wechat_key_guide_e2e.py`; it never captures keys or opens personal sources.

## Source and publication boundaries

An account refresh also checks for newly joined groups using the configured
Mac session and contact databases. It matches the exact group ID and membership
against the corresponding table in an authenticated numbered message database.
The group title comes from its contact record. The recovery bank stores the new
conversation under the verified account alongside its messages and source
evidence. Its group listing, message links and subsequent conversation refreshes
use the same session ID. A missing directory or unreadable message source can
leave the account refresh partial.

After a successful account comparison, the refresh also captures member snapshots
for verified group scopes in its starting archive inventory. Groups in the same
account share one authenticated contact database read. Each group must independently
pass the complete-member-set checks. An unavailable group does not invalidate
another group's verified snapshot or the completed message refresh. Membership
comparisons stay within the same account and source stream. When a member is absent
from a later complete list, the history shows the interval between observations
with an unknown departure reason.

The reader takes a stable in-memory group of main database, WAL, SHM and journal
identities. It authenticates SQLCipher 4 pages and committed WAL transactions, then
runs SQLite integrity checks. Account ownership, exact peer and known conversation
anchors must agree before the target conversation can be published. Witness reads
are limited to bounded, previously verified coordinates; they do not scan all bodies.

Excluded message coordinates retain their exact account, conversation, source
snapshot and local row identity. An authenticated committed database view can
retain these coordinates even when the WAL has an unread tail. Source coverage
remains incomplete. Targeted retries require matching signed coordinates. Older
runs with incomplete coordinates need another authenticated source scan. Recovering
an excluded sender requires a verified native identity mapping or another exact-event
witness.

Verified packets publish through the Mac recovery bank. The canonical archive is
unchanged. Existing native and imported source occurrences retain their identities
and provenance. Exact replay creates no additional bank candidate. Publication uses
an owner-private cross-process lock, all-input identity checks and a final
cancellation check immediately before replacement. Active source writes, identity
drift and unsupported data fail closed. Temporary runtime candidates are bounded;
the feature does not accumulate persistent plaintext source snapshots.

Older external publishers already loaded before the publication-lock change cannot
participate in that lock. Let those jobs finish before overlapping a UI refresh.

## Explicit native text selection

The resource-detail repair CLI accepts
`--indexed --policy native_literal_over_corroborated_fts_v1` for a captured,
exact-row manifest. It selects authenticated native plain text over a corroborated
search-index reconstruction only when the owner, conversation, server identifier,
message type and event time agree. A known sender or direction must also agree.
Both bodies must match after Unicode NFKC normalization. Compatibility-normalized
matches can have different original bytes. Simplified/traditional conversion and
differing clocks are outside this policy.

The separate derived index contains the selected native body, sender and typed
text metadata. Its entry retains the original row digest, prior text metadata and
authenticated native witness. Existing author-only entries can be superseded only
after their complete proof is replayed. Replacing an existing index leaves its
previous version available through the publication rollback copy.

Explicit policies use index version 2 and a distinct review-report version. Legacy
entries retain their original projection algorithm and hashes. Deploy a reader
that supports version 2 before publishing such a candidate. Staging and publication
both recheck the current input identities. A canonical bank whose only changed
identity field is ctime may be rebound only after its complete file SHA-256 matches
the proof captured before staging. The report and publication receipt preserve the
identity audit. Other input changes require a new review. A source change after
installation rolls back the candidate.

## Interpreter and shutdown

The application requires Python 3.14 or newer. Refresh runs in process when the
optional standard-library `compression.zstd` backend is available. A supported build
without that backend probes a local Python 3.14 or newer worker with Zstandard.
The worker must have the backend and cannot delegate again.
An explicit `AGENTIC_CONTEXT_WECHAT_PYTHON` disables fallback. A bare command name
must be found on `PATH`. To select an executable in the current directory explicitly,
include the directory component, as in `./python`. The probe and worker both use the
supplied launcher path, including a virtual environment's symbolic link.
Automatic discovery tries `python3` and `python3.14` on `PATH` before the macOS
installation paths. Only server-owned scope reaches its arguments, and public output
is bounded and allowlisted.

Application shutdown, parent EOF and cancellation stop the owned worker before
publication. Status errors remain generic and do not include private stderr or keys.
Verification uses the synthetic suites listed in [Testing](TESTING.md); it neither
refreshes production history nor demonstrates real-account completeness.
