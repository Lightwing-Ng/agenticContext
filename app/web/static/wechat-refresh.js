/* Code version: v1.19.0-codex.0 */

(function initializeWechatRefresh() {
    "use strict";

    const button = document.querySelector("[data-wechat-conversation-refresh], [data-wechat-account-refresh]");
    const banner = document.querySelector("[data-wechat-refresh-banner]");
    const bannerTitle = banner?.querySelector("[data-wechat-refresh-title]");
    const bannerCopy = banner?.querySelector("[data-wechat-refresh-copy]");
    const pendingReadSelector = '[data-wechat-read-pending][data-state="running"]';
    const resultKey = "agenticContextWechatRefreshV1";
    const pendingKey = "agenticContextWechatPendingRefreshV1";
    const contactReturnKey = "agenticContextWechatContactReturnV1";
    // The active refresh gets its full status watch after leaving the queue.
    const statusLifetime = 2 * 60 * 60 * 1_000;
    const statusOutageLimit = 30_000;
    const refreshStatusPath = /^\/api\/browser\/wechat\/refresh\/[A-Za-z0-9_-]{24,128}$/;
    const legacyStatusError = "The refresh status was lost. The local service may have restarted. "
        + "Reload this conversation to check for updates before trying again.";
    const formatCount = (count) => new Intl.NumberFormat("en-US").format(count);
    const messageCount = (count) => `${formatCount(count)} message${count === 1 ? "" : "s"}`;
    const wait = (milliseconds) => new Promise((resolve) => window.setTimeout(resolve, milliseconds));
    const memberSnapshotMessages = {
        saved: "Member snapshot saved.",
        partial: "Some member snapshots were saved; others could not be saved.",
        unavailable: "Local member list unavailable.",
        failed: "Member snapshot could not be saved.",
    };
    const accountMemberSnapshotMessages = {
        ...memberSnapshotMessages,
        saved: "Member snapshots saved.",
        unavailable: "Local member lists unavailable.",
        failed: "Member snapshots could not be saved.",
    };
    const excludedReasonCopy = {
        row_missing_zstd_dictionary: "required an unavailable compression dictionary",
        row_compressed_text_backend_unavailable: "required unavailable decompression support",
        row_wcdb_decode_failure: "could not be decoded",
        row_unsupported_storage_class: "used an unsupported storage format",
        row_unsupported_server_identifier: "had an unsupported message identifier",
        row_app_system_type_conflict: "had conflicting system message types",
        row_pat_scope_conflict: "conflicted with the conversation scope",
        row_missing_authenticated_sender: "had an unverified sender",
        row_unsupported_typed_projection: "used an unsupported message format",
        row_projection_rejected: "could not be verified for import",
    };
    let refreshing = false;

    function count(value) {
        const parsed = Number(value);
        return Number.isFinite(parsed) ? Math.max(0, Math.floor(parsed)) : 0;
    }

    function showNotice(title, copy, failed = false) {
        if (!(banner instanceof HTMLElement)) return;
        banner.classList.toggle("error", failed);
        banner.classList.toggle("notice", !failed);
        if (bannerTitle) bannerTitle.textContent = title;
        if (bannerCopy) {
            if (Array.isArray(copy)) {
                const list = document.createElement("ul");
                list.className = "notice-floating-banner-list";
                for (const line of copy) {
                    const item = document.createElement("li");
                    item.textContent = line;
                    list.append(item, "\n");
                }
                bannerCopy.replaceChildren(list);
            } else {
                const paragraph = document.createElement("p");
                paragraph.className = "notice-floating-banner-copy";
                paragraph.textContent = copy;
                bannerCopy.replaceChildren(paragraph);
            }
        }
        banner.hidden = false;
        banner.setAttribute("aria-hidden", "false");
    }

    const scopeIssueCopy = {
        scope_native_table_unavailable: "the source table could not be read",
        scope_native_row_budget_exceeded: "the source table exceeds the comparison limit",
        scope_archive_timeline_unverified: "the archived conversation could not be verified",
        scope_projection_failed: "the conversation could not be compared",
        scope_account_binding_unavailable: "the source account could not be verified",
    };
    const scopeRecheckCopy = {
        no_valid_previous_receipt: "no verified checkpoint exists yet",
        new_or_changed_source: "the source is new or changed",
        scope_not_previously_complete: "the previous comparison was incomplete",
        archive_or_projection_policy_changed: "the archive or its reader changed",
        ambiguous_or_changed_conversation: "the conversation needs a fresh identity or content check",
        source_not_fully_verified: "the source lacks a complete snapshot",
    };

    function comparisonReasons(value, labels, action) {
        return Object.entries(value || {}).filter(([reason, number]) => Object.hasOwn(labels, reason) && count(number))
            .map(([reason, number]) => `${formatCount(number)} source conversation${number === 1 ? "" : "s"} ${action} because ${labels[reason]}.`);
    }

    function comparisonDetails(snapshot) {
        const lines = reusedDetails(snapshot);
        lines.push(...comparisonReasons(snapshot.scope_issue_reasons, scopeIssueCopy, "skipped"));
        lines.push(...comparisonReasons(snapshot.scope_recheck_reasons, scopeRecheckCopy, "scheduled for comparison"));
        const repairs = count(snapshot.repair_dependent_scopes);
        if (repairs) lines.push(`${formatCount(repairs)} conversation${repairs === 1 ? "" : "s"} had a repair or conflict during this refresh.`);
        return lines;
    }

    function reusedDetails(snapshot) {
        const conversations = count(snapshot.reused_scopes);
        const rows = count(snapshot.reused_rows);
        const lines = [];
        if (conversations) lines.push(`${formatCount(conversations)} conversation${conversations === 1 ? "" : "s"} reused verified comparisons.`);
        if (rows) lines.push(`Reused prior comparisons for ${formatCount(rows)} source record${rows === 1 ? "" : "s"}.`);
        return lines;
    }

    function knownConflictCount(snapshot) {
        const known = snapshot.known_conflicts;
        return Number.isSafeInteger(known) && known >= 0 && known <= count(snapshot.conflicts)
            ? known : null;
    }

    function showResult(snapshot) {
        const added = count(snapshot.added);
        const upgraded = count(snapshot.upgraded);
        const reparsed = count(snapshot.reparsed);
        const total = count(snapshot.total);
        const actions = [];
        if (added) actions.push(`Added ${messageCount(added)}.`);
        if (snapshot.account && count(snapshot.parts_total)) {
            actions.push(`${formatCount(count(snapshot.parts_completed))} of ${formatCount(count(snapshot.parts_total))} selected sources completed.`);
        }
        if (snapshot.account && count(snapshot.checked)) {
            actions.push(`${formatCount(count(snapshot.checked))} source records checked in total.`);
        }
        const conflicts = count(snapshot.conflicts);
        if (conflicts) {
            actions.push(`${formatCount(conflicts)} source record${conflicts === 1 ? "" : "s"} conflicted with saved messages. Saved messages were kept.`);
            const known = knownConflictCount(snapshot);
            if (known !== null) {
                const newlyRecorded = conflicts - known;
                actions.push(`${formatCount(known)} conflict${known === 1 ? " was" : "s were"} already recorded; ${formatCount(newlyRecorded)} ${newlyRecorded === 1 ? "was" : "were"} newly recorded.`);
            }
        }
        if (upgraded) actions.push(`Restored ${formatCount(upgraded)} message placeholder${upgraded === 1 ? "" : "s"}.`);
        if (reparsed) actions.push(`Repaired details for ${messageCount(reparsed)}.`);
        if (!added && !upgraded && !reparsed) {
            actions.push(snapshot.partial ? "No new messages were added." : "No new messages found.");
        }
        actions.push(...comparisonDetails(snapshot));
        if (!snapshot.account) {
            actions.push(`The conversation ${added ? "now contains" : "contains"} ${messageCount(total)}.`);
        }
        if (snapshot.partial) {
            const coverage = coverageDetails(snapshot);
            actions.push(...(coverage.length || conflicts ? coverage : ["Some source records still need verification."]));
            for (const [reason, excluded] of Object.entries(safeExclusionReasons(snapshot))) {
                actions.push(`${formatCount(excluded)} record${excluded === 1 ? "" : "s"} ${excludedReasonCopy[reason]}.`);
            }
        }
        const memberSnapshot = memberSnapshotMessage(snapshot);
        if (memberSnapshot) actions.push(memberSnapshot);
        const subject = snapshot.account ? "WeChat account" : "Chat history";
        showNotice(`${subject}${snapshot.partial ? " refresh completed with gaps" : " refreshed"}`, actions);
        if (!snapshot.account && !snapshot.followLatest && bannerCopy &&
            !new URL(window.location.href).searchParams.get("q")) {
            const pages = document.querySelector('nav[aria-label="Message pages"]:not([data-wechat-read-placeholder])');
            const links = pages?.querySelectorAll('a[aria-label^="Message page "]');
            const lastPage = links?.[links.length - 1];
            if (lastPage && !lastPage.hasAttribute("aria-current")) {
                const link = document.createElement("a");
                link.href = lastPage.href;
                link.textContent = "Open latest messages";
                bannerCopy.append(link);
            }
        }
    }

    function historyObject() {
        const previous = window.history.state;
        return previous === null || (typeof previous === "object" && !Array.isArray(previous))
            ? { ...previous } : null;
    }

    function clearSavedResult() {
        const previous = historyObject();
        const result = previous?.[resultKey];
        if (!result || result.version !== 1 || result.url !== window.location.href) return;
        delete previous[resultKey];
        try {
            window.history.replaceState(previous, "", window.location.href);
        } catch (_) {
            // A restricted history entry must not hide a completed refresh result.
        }
    }

    function followLatestMessage(url) {
        const port = document.querySelector("[data-wechat-resources] [data-chat-scrollport]");
        if (!port) return;
        const listeners = new AbortController();
        const { signal } = listeners;
        let frame = 0;
        const observer = typeof ResizeObserver === "function" ? new ResizeObserver(schedule) : null;

        function stop() {
            listeners.abort();
            observer?.disconnect();
            window.cancelAnimationFrame(frame);
        }

        function schedule() {
            if (signal.aborted || frame) return;
            frame = window.requestAnimationFrame(() => {
                frame = 0;
                if (!port.isConnected || window.location.href !== url) return stop();
                if (port.scrollHeight - port.clientHeight - port.scrollTop > 1) {
                    port.scrollTop = port.scrollHeight;
                }
            });
        }

        // Fonts and the timestamp rail can reflow individual rows after load.
        // The scrollport's own height can stay constant throughout that reflow.
        observer?.observe(port);
        for (const row of port.children) observer?.observe(row);
        for (const event of ["wheel", "touchstart", "pointerdown"]) {
            port.addEventListener(event, stop, { passive: true, signal });
        }
        document.addEventListener("keydown", (event) => {
            if (["ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End", " ", "Tab"].includes(event.key)) stop();
        }, { signal });
        window.addEventListener("pagehide", stop, { once: true, signal });
        window.addEventListener("pageshow", schedule, { once: true, signal });
        window.addEventListener("resize", schedule, { passive: true, signal });
        document.fonts?.ready.then(schedule);
        schedule();
    }

    function restoreResult() {
        if (!(banner instanceof HTMLElement)) return;
        let result = historyObject()?.[resultKey];
        if (!result || result.version !== 1 || result.url !== window.location.href) return;
        if (result.error === legacyStatusError) {
            result = { account: result.account === true, interrupted: true, publicationUnknown: true };
            saveResult(window.location.href, result);
        }
        if (!result.interrupted && !(result.account && result.error) && !document.querySelector(pendingReadSelector)) {
            clearSavedResult();
        }
        showRefreshResult(result);
        if (result.followLatest === true) followLatestMessage(result.url);
    }

    function showRefreshResult(result) {
        const scope = result.account ? "WeChat account" : "Chat history";
        if (result.interrupted) {
            if (result.publicationUnknown === false) {
                showNotice(`${scope} refresh interrupted`,
                    "The local service stopped before this refresh finished. You can try again.");
            } else {
                showNotice(`${scope} refresh status unavailable`,
                    "The local service could not confirm the result. Reload this view to check for saved changes before trying again.");
            }
        } else if (result.error) {
            showNotice(`Unable to refresh ${result.account ? scope : "chat history"}`, result.error, true);
        } else {
            showResult(result);
        }
    }

    function saveResult(destination, result) {
        const previous = historyObject();
        if (!previous) return;
        try {
            window.history.replaceState({
                ...previous, [resultKey]: { version: 1, url: destination, ...result },
            }, "", destination);
        } catch (_) {
            // Open the updated records even if this entry cannot store the result.
        }
    }

    function refreshStatusUrl(value) {
        if (typeof value !== "string") return null;
        try {
            const url = new URL(value, window.location.href);
            if (url.origin === window.location.origin && refreshStatusPath.test(url.pathname)
                && !url.search && !url.hash && !url.username && !url.password) {
                return url.pathname;
            }
        } catch (_) {
            // Accept only the local refresh status route.
        }
        return null;
    }

    function savePendingRefresh(statusUrl, expiresAt) {
        const previous = historyObject();
        if (!previous) return;
        const url = window.location.href;
        if (statusUrl) {
            previous[pendingKey] = { url, statusUrl, expiresAt };
        } else if (previous[pendingKey]?.url === url) {
            delete previous[pendingKey];
        } else {
            return;
        }
        try {
            window.history.replaceState(previous, "", url);
        } catch (_) {
            // A restricted history entry can still display the current refresh.
        }
    }

    function getPendingRefresh() {
        const pending = historyObject()?.[pendingKey];
        return pending?.url === window.location.href ? pending : null;
    }

    function reloadAfterRefresh(snapshot, account) {
        const previous = historyObject();
        const destination = new URL(window.location.href);
        const pageSize = count(button.dataset.wechatRefreshFollowPageSize);
        const total = count(snapshot.total);
        const failed = snapshot.state === "failed";
        const visibleTotal = button.dataset.wechatRefreshVisibleTotal;
        const conversationGrew = count(snapshot.added) > 0 ||
            (visibleTotal !== undefined && total > count(visibleTotal));
        const followLatest = !failed && !account && pageSize > 0 && conversationGrew && total > 0
            && !destination.hash && previous?.[contactReturnKey]?.url !== destination.href;
        if (followLatest) {
            const latestPage = Math.ceil(total / pageSize);
            const requestedPage = count(destination.searchParams.get("page")) || 1;
            if (latestPage !== requestedPage) destination.searchParams.set("page", String(latestPage));
        }
        saveResult(destination.href, {
            account,
            followLatest,
            added: count(snapshot.added),
            parts_completed: count(snapshot.parts_completed),
            parts_total: count(snapshot.parts_total),
            checked: count(snapshot.checked),
            conflicts: count(snapshot.conflicts),
            ...(knownConflictCount(snapshot) !== null ? { known_conflicts: knownConflictCount(snapshot) } : {}),
            reused_rows: count(snapshot.reused_rows),
            reused_scopes: count(snapshot.reused_scopes),
            repair_dependent_scopes: count(snapshot.repair_dependent_scopes),
            scope_issue_reasons: snapshot.scope_issue_reasons,
            scope_recheck_reasons: snapshot.scope_recheck_reasons,
            upgraded: count(snapshot.upgraded),
            reparsed: count(snapshot.reparsed),
            total,
            partial: snapshot.partial === true,
            skipped_parts: count(snapshot.skipped_parts),
            unavailable_parts: count(snapshot.unavailable_parts),
            excluded: count(snapshot.excluded),
            excluded_reasons: safeExclusionReasons(snapshot),
            member_snapshot: snapshot.member_snapshot,
            error: failed ? refreshError(snapshot) : undefined,
        });
        if (destination.href === window.location.href) window.location.reload();
        else window.location.replace(destination.href);
    }

    async function payload(response) {
        const value = await response.json().catch(() => null);
        return value && typeof value === "object" && !Array.isArray(value) ? value : {};
    }

    function progressCopy(snapshot, account, { showSourceCounts = true, listSource = false } = {}) {
        if (snapshot.phase === "queued") {
            return {
                copy: "This refresh is queued. It will start automatically after earlier refreshes finish saving.",
                details: [],
            };
        }
        const total = count(snapshot.parts_total);
        const current = count(snapshot.part_current);
        const completed = count(snapshot.parts_completed);
        const position = current > 0 && current <= total ? `${formatCount(current)} of ${formatCount(total)}` : "";
        const source = position ? `source ${position}` : "available chat sources";
        const phases = {
            preparing: account ? "Preparing chat sources for this account." : "Preparing available chat sources.",
            members: account ? "Saving local group member snapshots." : "Saving the local group member snapshot.",
            reading: `Reading ${listSource ? "chat sources" : source}.`,
            archive: "Preparing the saved conversation for comparison.",
            comparing: listSource ? "Comparing stored records. New messages are counted after saving."
                : `Comparing stored records in ${source}. New messages are counted after saving.`,
            checking: "Validating possible changes.",
            saving: "Saving verified changes.",
            verifying: account ? "Checking the updated account." : "Checking the updated conversation.",
            complete: account ? "WeChat account refreshed." : "Chat history refreshed.",
        };
        const phase = Object.hasOwn(phases, snapshot.phase) ? snapshot.phase : "preparing";
        const details = [];
        if (listSource && position && ["reading", "comparing"].includes(phase)) {
            details.push(`Source ${position}.`);
        }
        if (showSourceCounts && total && completed >= total) {
            const formatted = formatCount(total);
            details.push(`Source scan complete (${formatted} of ${formatted}).`);
        } else if (showSourceCounts && total && !["preparing", "reading", "comparing"].includes(phase)) {
            details.push(`${formatCount(completed)} of ${formatCount(total)} sources processed.`);
        }
        if (phase !== "preparing" && phase !== "archive") {
            const sourceRows = !account && phase === "comparing" ? count(snapshot.part_rows_processed) : 0;
            const checked = count(snapshot.checked) + sourceRows;
            const candidates = count(snapshot.candidates);
            details.push(`${formatCount(checked)} source record${checked === 1 ? "" : "s"} checked in total.`);
            details.push(`${formatCount(candidates)} candidate record${candidates === 1 ? "" : "s"} selected for verification.`);
        }
        details.push(...comparisonDetails(snapshot), ...coverageDetails(snapshot));
        return { copy: phases[phase], details };
    }

    function sourceScanProgress(snapshot) {
        if (snapshot.state !== "running" || !["reading", "comparing"].includes(snapshot.phase)) return null;
        const total = count(snapshot.parts_total);
        const processed = count(snapshot.parts_completed);
        if (processed >= total) return null;
        return { label: "WeChat refresh source processing progress", unit: "sources", total, processed };
    }

    function refreshProgress(snapshot, sources, account) {
        if (!sources) return null;
        const current = count(snapshot.part_current);
        const records = count(snapshot.part_rows_total);
        const processed = count(snapshot.part_rows_processed);
        if (snapshot.phase === "comparing" && processed < records && current > 0 && current <= sources.total) {
            return {
                label: `Source ${formatCount(current)} of ${formatCount(sources.total)} record processing progress`,
                unit: account ? "scheduled records" : "stored records",
                total: records,
                processed,
            };
        }
        return sources;
    }

    function coverageDetails(snapshot) {
        const lines = [];
        const skipped = count(snapshot.skipped_parts);
        if (skipped) lines.push(`${formatCount(skipped)} source${skipped === 1 ? "" : "s"} could not be verified.`);
        const unavailable = count(snapshot.unavailable_parts);
        if (unavailable) lines.push(`${formatCount(unavailable)} additional account source${unavailable === 1 ? " needs" : "s need"} verified keys.`);
        const excluded = count(snapshot.excluded);
        if (excluded) lines.push(`${formatCount(excluded)} record${excluded === 1 ? "" : "s"} could not be processed.`);
        return lines;
    }

    function safeExclusionReasons(snapshot) {
        const reasons = snapshot.excluded_reasons;
        if (!reasons || typeof reasons !== "object" || Array.isArray(reasons)) return {};
        const counts = {};
        let total = 0;
        for (const [reason, quantity] of Object.entries(reasons)) {
            if (!Object.hasOwn(excludedReasonCopy, reason) || !Number.isSafeInteger(quantity) || quantity <= 0) return {};
            counts[reason] = quantity;
            total += quantity;
        }
        return total === count(snapshot.excluded) ? counts : {};
    }

    function memberSnapshotMessage(snapshot) {
        const status = snapshot.member_snapshot;
        const messages = snapshot.account ? accountMemberSnapshotMessages : memberSnapshotMessages;
        return typeof status === "string" && Object.hasOwn(messages, status)
            ? messages[status]
            : "";
    }

    function refreshError(snapshot) {
        const message = snapshot.error || snapshot.message || "The chat history refresh failed.";
        const memberSnapshot = memberSnapshotMessage(snapshot);
        return memberSnapshot ? `${message}\n${memberSnapshot}` : message;
    }

    async function waitForRefresh(statusUrl, expiresAt, onProgress) {
        let outageStart;
        while (statusUrl && (expiresAt === null || Date.now() < expiresAt)) {
            await wait(1_000);
            const controller = new AbortController();
            const timeout = window.setTimeout(() => controller.abort(), 10_000);
            try {
                const response = await fetch(statusUrl, {
                    cache: "no-store",
                    headers: { Accept: "application/json" },
                    redirect: "error",
                    signal: controller.signal,
                });
                if (response.status === 404) break;
                if (response.ok) {
                    const snapshot = await payload(response);
                    if (snapshot.state === "interrupted") return snapshot;
                    if (["succeeded", "failed"].includes(snapshot.state)) {
                        onProgress(snapshot);
                        return snapshot;
                    }
                    if (snapshot.state === "running") {
                        outageStart = undefined;
                        if ((snapshot.phase === "queued") !== (expiresAt === null)) {
                            expiresAt = snapshot.phase === "queued" ? null : Date.now() + statusLifetime;
                            savePendingRefresh(statusUrl, expiresAt);
                        }
                        onProgress(snapshot);
                        continue;
                    }
                }
            } catch (_) {
                // The service can briefly be unavailable during a restart.
            } finally {
                window.clearTimeout(timeout);
            }
            outageStart ??= Date.now();
            if (Date.now() - outageStart >= statusOutageLimit) return { state: "status-unavailable" };
        }
        return { state: "interrupted" };
    }

    banner?.querySelector("[data-wechat-refresh-dismiss]")?.addEventListener("click", clearSavedResult);
    restoreResult();
    if (!(button instanceof HTMLButtonElement)) return;

    async function refresh(pending) {
        if (refreshing || (!pending && button.disabled)) return;
        const endpoint = button.dataset.wechatRefreshUrl;
        const sessionId = button.dataset.wechatSessionId;
        const accountId = button.dataset.wechatAccountId;
        if (!endpoint || !(accountId || sessionId)) return;
        const account = Boolean(accountId);
        const scope = account ? "WeChat account" : "chat history";
        const originalUrl = window.location.href;
        const readRetry = account && document.querySelector("[data-wechat-read-retry]");
        clearSavedResult();
        refreshing = true;
        const idleDisabled = button.disabled;
        button.disabled = true;
        if (readRetry) readRetry.disabled = true;
        button.setAttribute("aria-busy", "true");
        const idleLabel = button.getAttribute("aria-label") || `Refresh ${scope}`;
        const idleTitle = button.title;
        button.setAttribute("aria-label", `Refreshing ${scope}…`);
        button.title = `Refreshing ${scope}…`;
        if (banner instanceof HTMLElement) banner.hidden = true;
        const title = `Refreshing ${scope}`;
        const initialCopy = progressCopy({ phase: "preparing" }, account);
        const activity = window.CacheActivity?.track({
            id: "wechat:refresh",
            label: title,
            unit: "sources",
            message: initialCopy.copy,
            showMeter: false,
        }, () => notice?.reopen());
        const notice = window.CacheWaitModal?.show({
            title,
            ...initialCopy,
            returnFocus: activity?.trigger,
        });
        const showProgress = (snapshot) => {
            const sources = sourceScanProgress(snapshot);
            const progress = refreshProgress(snapshot, sources, account);
            notice?.update({
                ...progressCopy(snapshot, account, { showSourceCounts: progress?.unit !== "sources", listSource: true }),
                progress,
            });
            const { copy, details } = progressCopy(snapshot, account, { showSourceCounts: !sources });
            activity?.update({
                message: [copy, ...details].join(" "),
                showMeter: Boolean(sources),
                total: sources?.total,
                processed: sources?.processed,
            });
        };

        let outcome;
        let reloading = false;
        try {
            let result;
            if (pending) {
                result = await waitForRefresh(refreshStatusUrl(pending.statusUrl), pending.expiresAt, showProgress);
            } else {
                const response = await fetch(endpoint, {
                    method: "POST",
                    cache: "no-store",
                    headers: { Accept: "application/json", "Content-Type": "application/json" },
                    body: JSON.stringify(account ? { account_id: accountId } : { session_id: sessionId }),
                });
                result = await payload(response);
                if (!response.ok) {
                    throw new Error(result.error || `Unable to start the ${scope} refresh.`);
                }
                if (window.location.href !== originalUrl) return;
                if (result.state === "running") {
                    showProgress(result);
                    const statusUrl = refreshStatusUrl(result.status_url);
                    const expiresAt = result.phase === "queued" ? null : Date.now() + statusLifetime;
                    if (statusUrl) savePendingRefresh(statusUrl, expiresAt);
                    result = await waitForRefresh(statusUrl, expiresAt, showProgress);
                }
            }
            if (window.location.href !== originalUrl) return;
            if (result.state !== "status-unavailable") savePendingRefresh();
            if (result.state === "failed" && result.member_snapshot !== "saved") {
                throw new Error(refreshError(result));
            }
            if (["succeeded", "failed"].includes(result.state)) {
                reloadAfterRefresh(result, account);
                reloading = true;
                return;
            }
            outcome = { account, interrupted: true, publicationUnknown: result.publication_unknown !== false };
        } catch (error) {
            outcome = { account, error: error instanceof Error ? error.message : `The ${scope} refresh failed.` };
        } finally {
            if (!reloading) {
                notice?.finish();
                activity?.finish();
                refreshing = false;
                button.disabled = idleDisabled;
                if (readRetry) readRetry.disabled = false;
                button.removeAttribute("aria-busy");
                button.setAttribute("aria-label", idleLabel);
                button.title = idleTitle;
            }
        }
        if (window.location.href !== originalUrl) return;
        if (account || outcome.interrupted) saveResult(originalUrl, outcome);
        showRefreshResult(outcome);
        if (account) window.dispatchEvent(new Event("wechat:account-refresh-settled"));
    }

    button.addEventListener("click", () => refresh(getPendingRefresh()));
    const pending = getPendingRefresh();
    if (pending) refresh(pending);
})();
