# Mac WeChat conversation refresh

Documentation version: `v1.4.0-codex.0`

Local resources shows Refresh chat history immediately before Share on a private
or group conversation when local, owner-private database-key metadata matches its
verified native account. It does not expose the action for official accounts,
unclassified conversations, unconfigured accounts or nonlocal requests.

A refresh for the same account or conversation reuses its queued or running job.
The service accepts up to 32 jobs, including the active one. Queued jobs start in
submission order after the preceding job finishes. Each reads the latest archive
before comparing or saving changes.
The existing centered waiting card reports progress, followed by a result notice.
Success reloads the exact current URL and retains unrelated history state. Partial
source coverage is explicit and does not establish complete account recovery.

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

Open or reload a conversation to see its live rows alongside archive messages.
The green dot on its refresh button indicates a caught-up listener for the selected
account. The tooltip and assistive description report its state. Reduced Motion
shows a steady dot. The list totals follow the verified archive snapshot.
The monitor stores the last observed gap per shard. A stopped machine or a WAL
generation that disappeared before observation may leave an original unavailable.

## First-use key setup guide

On the local macOS WeChat page, `Set up WeChat keys` opens a centered, dismissible
frosted-glass dialog. A missing key configuration opens it once for each selected
account in that browser. The overview only opens it automatically when none of its
known native accounts has configured message keys. Unreadable metadata is reported
as unavailable rather than as a first-use setup. Existing configured accounts keep
the manual entrypoint without an automatic interruption.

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

The reader takes a stable in-memory group of main database, WAL, SHM and journal
identities. It authenticates SQLCipher 4 pages and committed WAL transactions, then
runs SQLite integrity checks. Account ownership, exact peer and known conversation
anchors must agree before the target conversation can be published. Witness reads
are limited to bounded, previously verified coordinates; they do not scan all bodies.

Verified packets publish through the Mac recovery bank. The canonical archive is
unchanged. Existing native and imported source occurrences retain their identities
and provenance. Exact replay creates no additional bank candidate. Publication uses
an owner-private cross-process lock, all-input identity checks and a final
cancellation check immediately before replacement. Active source writes, identity
drift and unsupported data fail closed. Temporary runtime candidates are bounded;
the feature does not accumulate persistent plaintext source snapshots.

Older external publishers already loaded before the publication-lock change cannot
participate in that lock. Let those jobs finish before overlapping a UI refresh.

## Interpreter and shutdown

The application still supports Python 3.13 or newer. A refresh requires the standard
Zstandard capability provided by Python 3.14 or newer; a 3.13 application host probes
a local compatible worker without replacing or restarting the host interpreter.
`AGENTIC_CONTEXT_WECHAT_PYTHON` can select that worker explicitly. Only server-owned
scope reaches its arguments, and public output is bounded and allowlisted.

Application shutdown, parent EOF and cancellation stop the owned worker before
publication. Status errors remain generic and do not include private stderr or keys.
Verification uses the synthetic suites listed in [Testing](TESTING.md); it neither
refreshes production history nor demonstrates real-account completeness.
