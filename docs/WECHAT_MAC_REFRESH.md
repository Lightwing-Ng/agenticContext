# Mac WeChat conversation refresh

Documentation version: `v1.2.2-codex.0`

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

After a successful account comparison, member snapshots are also captured for its
verified group scopes. Groups in the same account share one authenticated contact
database read. Each group must independently pass the existing complete-member-set
checks; an unavailable group must not invalidate another group's verified snapshot
or the completed message refresh. Membership comparisons stay within the same
account and source stream. A member absent from a later complete list is shown as
no longer listed between the two observations, with an unknown departure reason.

Excluded message coordinates retain their exact account, conversation, source
snapshot and local row identity. An authenticated committed database view can
retain these coordinates even when the WAL has an unread tail; this does not mark
source coverage as complete. Targeted retries require matching signed coordinates.
Older runs with incomplete coordinates need another authenticated source scan.
Recovering an excluded sender still requires a verified native identity mapping
or another exact-event witness; a matching display name alone is insufficient.

## Explicit native text selection

The resource-detail repair CLI accepts
`--indexed --policy native_literal_over_corroborated_fts_v1` for a captured,
exact-row manifest. This policy selects authenticated native plain text over a
corroborated search-index reconstruction only when the owner, conversation,
server identifier, message type and event time agree. A known sender or direction
must not conflict. Both bodies must match after Unicode NFKC normalization; this
is a source preference for compatibility-normalized text, not a claim that the
original bytes were identical. Simplified/traditional conversion and differing
clocks are outside this policy.

The selected native body, sender and typed text metadata are derived in a separate
index. The original archive stays unchanged, and the entry retains the original
row digest, prior text metadata and authenticated native witness. Existing
author-only entries can be superseded only after their complete proof is replayed.
The previous index remains available through the publication rollback copy.

Explicit policies use index version 2 and a distinct review-report version. Legacy
entries retain their original projection algorithm and hashes. Deploy a reader
that supports version 2 before publishing such a candidate: an old reader rejects
the new index, and an old publisher rejects its versioned review report. Staging
and publication both recheck the current input identities. A canonical bank whose
only changed identity field is ctime may be rebound only after its complete file
SHA-256 matches the proof captured before staging. The report and publication
receipt preserve the uninterrupted identity audit. Other input changes require a
new review, and any source change after installation rolls back the candidate.

## Existing local configuration

The feature consumes the existing key registry under
`~/Library/Application Support/agenticContext/WeChat Recovery/Keys/`, using
`macos-*/verified-db-keys*.jsonl`. Key files must be resident, bounded, owner-only
regular files without symlink indirection. Native sources remain under the standard
Mac WeChat container's `xwechat_files` directory. Eligibility reads metadata only;
clicking Refresh is the explicit boundary for opening the configured source.

There is no key-capture, process-injection or key-entry flow. Keys, source paths and
plaintext are never returned to the browser or included in public status. The HTTP
API accepts only the canonical session ID, not account, peer, database or key inputs.
POST and status responses are private and noncacheable, behind the application's
existing access and origin checks and an additional loopback requirement.

## Source and publication boundaries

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
