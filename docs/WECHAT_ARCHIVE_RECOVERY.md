# Recover a WeChat archive view after a remount

Documentation version: `v1.2.0-codex.0`

Use this runbook when Local resources stalls at a loading placeholder, shows only the primary
archive, or reports a lower message count after a disk remount, storage migration, or reader
update. Start by recording the selected account, conversation type, search terms, coverage
label, and the conversation, message, and source counts. Keep the account identifier and
incident evidence in an owner-private record.

## Automatic recovery on macOS

The [summary worker](../app/core/storage/wechat_summary_worker.py) runs when the application
starts and when its archive inputs change. After the inputs settle, the
[remount verifier](../app/core/wechat_archive_remount.py) checks for a signed version 3
receipt with a digest for every relocated file. No cloud connection or external workstation
is needed. An unchanged mount skips this work. The worker holds the web refresh, global
refresh and Mac publication locks while it verifies a new mount.

Automatic recovery requires a consistent device change across the original files. Inodes,
sizes, modification times, change times and the full file digests must still match.
A newer published Mac bank must meet the additional evidence rules below. The worker saves
the old and new receipts and a verification report in a private `browser_cache/remount-*`
directory before it atomically installs the receipt. It checks every reader binding again,
observes the new receipt identity, and rebuilds the current overview and account summaries.
The verifier never rewrites message databases, imports a backup or removes a source.

During verification a labeled primary-only view can remain available. A message link
that needs an incomplete timeline returns HTTP 503. Retry the original link when the
summary is ready. A verified link must resolve to the correct account, conversation,
page and message anchor. If verification cannot establish the required evidence, the
worker backs off and retries. Investigate persistent failures using the checks below.
Keep the active receipt, private signing key, live capture and recovery generations intact.

## Identify what the page can prove

| Evidence | What it establishes |
| --- | --- |
| Verified primary archive | The account's verified native primary partition can supply its own conversations and messages while supplemental validation is pending. Record these counts as primary-only. |
| Older signed summary | Verify its signature with the existing owner-private key. Record its timestamp, account, filters, and per-source counts as historical evidence. A signature authenticates the saved result. The normal reader decides whether its old pin qualifies for a limited navigation preview. |
| Current verified summary and timeline | The current reader has validated the inputs, account and conversation bindings, and applicable timeline layers. The selected account's full view is ready when that result is served for the same filters. |

An account-wide count can include several source partitions with overlapping records. A search
may instead show messages in matching conversations. Compare the same account, filters, source
set, and coverage level before investigating a difference.

## Establish whether the archive bytes changed

1. Identify the published primary history, resource catalogs and sidecars, Mac bank and
   publication metadata, secondary completions, resource details, iPad supplement, contacts,
   and existing relocation and summary receipts. Note which optional artifacts are absent or
   unavailable. A cloud placeholder requires separate recovery of the preserved file before
   its bytes can be checked.
2. Record device ID (`dev`), inode, file size, modification time (`mtime`), and change time
   (`ctime`) for each applicable input. Check the reader code and runtime generation separately.
   A remount can change device ID and change time while preserving bytes. Unchanged inode,
   size, modification time, or counts alone cannot establish equality.
3. Compare a fresh full-file SHA-256 against a trusted pre-change digest of each affected file.
   Authenticate the earlier evidence before using it. Hash only stable, independently identified
   files, checking the opened file and path identities before and after the complete read.
   Published SQLite inputs must satisfy the reader's completeness requirements. A live native
   database and its WAL, SHM, and journal follow the separate source capture rules in
   [Operations](OPERATIONS.md#read-authenticated-wechat-for-mac-sources).
4. With equal bytes and verified old and new identities, use the
   [relocation recovery command](../scripts/refresh_wechat_archive_relocation.py).
   Start with the read-only invocation. Publish only once all required artifacts have passed
   verification and the new workstation is ready to retain the candidate and rollback.
   The command preserves the original evidence and binds each permitted reader artifact and
   dependency to its verified new identity. The
   [relocation verifier](../app/core/wechat_archive_relocation.py) checks the exact mapping and
   the private signature. Let the current reader rebuild summaries for a new code or runtime
   generation. When a digest differs or trusted pre-change evidence is missing, validate or
   rebuild the affected layer from its authenticated source, or restore a separately verified
   rollback generation. Keep unverified layers unavailable until that proof exists.

```bash
python3 -B scripts/refresh_wechat_archive_relocation.py \
  --local-store /path/to/local_store \
  --prior-verification /path/to/previous/verification.json

python3 -B scripts/refresh_wechat_archive_relocation.py \
  --local-store /path/to/local_store \
  --prior-verification /path/to/previous/verification.json \
  --publish --workstation /path/to/new/recovery-workstation
```

Keep the successful workstation's `verification.json` with its signed candidate and rollback.
Legacy receipts require the trusted prior report. Version 3 includes the file digests in
the signed receipt. Omit `--prior-verification` to check the installed version 3 baseline.
If supplied, the report must identify the installed receipt and agree with its digests.

A later Mac publication can have different bytes. Verify a signed full-file digest for
that generation. On a remount, a newer bank with an authenticated validation record can
also be verified by matching its previous device, exact file identity, dependencies,
relocation receipt and signed manifest, then checking the SQLite schema, integrity, row
digest, revisions and retained clocks. Only a successful check can enroll that generation's
freshly computed physical digest. A digest mismatch for the same generation blocks recovery.

Run the isolated recovery and navigation tests with synthetic stores:

```bash
TZ=UTC ./scripts/test.sh tests/test_refresh_wechat_archive_relocation.py \
  tests/test_wechat_archive_relocation.py tests/test_wechat_summary_worker.py \
  tests/test_wechat_account_summary.py tests/test_wechat_contact_analysis_routes.py
```

## Preserve the rollback boundary

- Before planned storage changes, retain a verified rollback generation and its complete
  file inventory, source identities, full SHA-256 digests, signed publication evidence, and
  matching reader revision. Before an incident repair, preserve the existing generation and
  receipts before modifying any published artifact. Keep the signing key in its owner-private
  runtime location and retain that private custody through a host migration.
- Use an owner-private, independent candidate and rollback location. Confirm that no older
  maintenance process can publish outside the current cross-process lock. Use the current
  publisher's lock and final generation checks for atomic replacement on the target filesystem.
  Read back the published generation and recheck its input pins before accepting it. For
  multiple dependent artifacts, follow the publisher's ordered publication and rollback procedure.
- On failed verification, input drift, lock contention, or failed readback, preserve both
  generations and the failure evidence. Use the publisher's verified rollback procedure if a
  replacement has already been made. Deleting archive databases, editing stored `stat` fields,
  weakening validation, and restarting the service by itself are outside the recovery procedure.

## Validate the current view in dependency order

1. Prove primary history identity, schema, and the intended native account partition. Record
   primary counts by partition and confirm the conversation type and search filters.
2. Check the resource timeline and catalogs, then media placeholders and media event indexes.
   Check the Mac recovery sidecar and bank against their exact dependencies and publication
   evidence. Continue with secondary completions and resource details. Validate an applicable
   iPad supplement only against its verified upstream timeline. Confirm contacts separately
   before accepting the overview's display identity. Check expected absent optional layers
   without treating an unavailable layer as absent. Follow the application's
   [timeline construction](../app/core/wechat_archive.py#L1143) and record the first failed layer.
3. Read the full selected-account overview through Local resources. Confirm that the current
   verified summary supplies its conversation, message, and source counts. Reconcile those
   actual counts against a same-scope pre-incident receipt, accounting for any independently
   verified additions or corrections. Compare the signed message sum with the displayed total
   and record event deduplication or supplemental grouping adjustments separately. A completed
   task, a loaded first page, or a plausible-looking total alone cannot establish recovery.
4. Verify a representative conversation from the verified primary source and any affected
   supplemental source. A large conversation can have its own pending read after the account
   overview is ready. Check its read status and confirm that the full detail renders. When
   a detail read reports that saved records changed, check the account overview and the
   conversation's live revision independently. A detail read fixes a live sequence ceiling
   for its timeline. Normal appends beyond that ceiling can proceed while the page is built
   or opened. For up to five minutes, opening the same view can use the verified result
   while a current view is being prepared. Archive or live database replacement, event proof
   changes, and older events routed into the verified prefix require a new read.
5. For a group that repeatedly returns to the loading screen, record the exact account,
   session, search and page, read task state, rendered message count, and live sequence
   before and after one navigation. Confirm that the completed task actually delivers a
   page, then reopen and check that a newer capture can be read. Use the
   [active-group fixtures](../tests/test_wechat_browser_read.py) to exercise append and
   replacement. Use an isolated checkout for Python changes while the serving process holds
   the refresh lease. The refresh process rechecks comparison code even with hot reload
   disabled. An edit to the served checkout can block checkpoint writes or invalidate reused
   comparisons. Deploy when the active and queued refresh jobs have released the lease.
   Check scoped navigation and search and reconcile their counts with their filters.
   Keep archive verification read-only unless a refresh or export is separately authorized.
