/* Code version: v1.5.3-codex.0 */

(function initializeWechatReadPage() {
    "use strict";
    const root = document.querySelector("[data-wechat-read-pending]");
    const guardKey = "agenticContextWechatReadReloadV1";
    if (!root) {
        const state = window.history.state;
        if (state && typeof state === "object" && state[guardKey]) {
            const next = { ...state };
            delete next[guardKey];
            window.history.replaceState(next, "", window.location.href);
        }
        return;
    }
    const originalUrl = window.location.href;
    const title = root.querySelector("[data-wechat-read-title]");
    const copy = root.querySelector("[data-wechat-read-copy]");
    const retry = root.querySelector("[data-wechat-read-retry]");
    const placeholders = root.closest(".browser-workspace").querySelectorAll("[data-wechat-read-placeholder]");
    const keepAccountPreview = root.dataset.wechatReadAccountPreview === "true";
    const primaryArchivePreview = root.dataset.wechatReadPrimaryPreview === "true";
    const signedAccountPreview = keepAccountPreview && !primaryArchivePreview;
    const accountSearch = root.dataset.wechatAccountSearch === "true";
    const conversation = Boolean(root.closest(".browser-wechat-session"));
    // A replacement may itself become stale before the matching document reloads.
    let canFollowOnce = accountSearch || ((conversation || keepAccountPreview)
        && window.history.state?.[guardKey]?.url !== originalUrl);
    let stopped = false;
    let reads = 0;
    let statusUrl = root.dataset.statusUrl;
    let retryUrl = root.dataset.retryUrl;
    let pollRun = 0;
    let deferredReady = null;
    let resumable = root.dataset.state === "running" && Boolean(statusUrl);
    const statusOutageLimit = 30_000;
    const wait = (milliseconds) => new Promise((resolve) => window.setTimeout(resolve, milliseconds));

    function address(value) {
        const url = new URL(value, originalUrl);
        if (url.origin !== window.location.origin || !url.pathname.startsWith("/api/browser/wechat/read/")) {
            throw new Error("The saved-view status address is unavailable.");
        }
        return url.href;
    }

    async function requestTask(value, method = "GET", readSnapshot = method === "GET") {
        const url = address(value);
        const controller = new AbortController();
        const timeout = window.setTimeout(() => controller.abort(), 10_000);
        try {
            const response = await fetch(url, {
                method,
                cache: "no-store",
                headers: { Accept: "application/json" },
                signal: controller.signal,
            });
            const snapshot = readSnapshot && response.ok ? await response.json() : null;
            return { status: response.status, ok: response.ok, snapshot };
        } finally {
            window.clearTimeout(timeout);
        }
    }

    function fail(message, keepPreview = false) {
        resumable = false;
        root.dataset.state = "failed";
        let showingPreview = false;
        for (const placeholder of placeholders) {
            if (keepPreview && !placeholder.hidden && placeholder.hasAttribute("data-wechat-read-preview")) {
                showingPreview = true;
                continue;
            }
            placeholder.hidden = true;
            placeholder.removeAttribute("aria-busy");
        }
        if (title) title.hidden = false;
        if (copy) {
            const previewMessage = primaryArchivePreview
                ? "Showing conversations from the primary archive."
                : "Showing the last verified conversations.";
            copy.textContent = showingPreview ? `${message} ${previewMessage}` : message;
        }
        if (retry) retry.hidden = false;
    }

    function canReloadCurrentView() {
        return !stopped && window.location.href === originalUrl
            && !document.documentElement.hasAttribute("data-navigation-target");
    }

    function accountRefreshIsRunning() {
        return Boolean(document.querySelector('[data-wechat-account-refresh][aria-busy="true"]'));
    }

    function ready(snapshot) {
        if (!canReloadCurrentView()) return;
        if (accountRefreshIsRunning()) {
            deferredReady = snapshot;
            return;
        }
        const previous = window.history.state;
        const guard = previous?.[guardKey];
        if (guard?.url === originalUrl && (snapshot.expired || !guard.expired)) {
            fail("Saved records are still being checked. Try loading this view again.", keepAccountPreview);
            return;
        }
        window.history.replaceState({
            ...(previous && typeof previous === "object" ? previous : {}),
            [guardKey]: { url: originalUrl, task_id: snapshot.task_id, generation: snapshot.generation, expired: Boolean(snapshot.expired) },
        }, "", originalUrl);
        stopped = true;
        resumable = false;
        window.location.reload();
    }

    async function subscribeToCurrentSource(run) {
        const { ok, snapshot } = await requestTask(retryUrl, "POST", true);
        if (!canReloadCurrentView() || run !== pollRun) return false;
        const token = snapshot?.task_id;
        if (!ok || typeof token !== "string" || !/^[A-Za-z0-9_-]{24,128}$/.test(token)
            || token === root.dataset.taskId || !Number.isSafeInteger(snapshot.generation) || snapshot.generation < 1
            || !["running", "succeeded", "failed"].includes(snapshot.state)) {
            fail("The new saved-view task is unavailable. Try loading this view again.", true);
            return false;
        }
        let status, retryAddress;
        try {
            status = address(snapshot.status_url);
            retryAddress = address(snapshot.retry_url);
        } catch (_) {
            fail("The new saved-view task is unavailable. Try loading this view again.", true);
            return false;
        }
        if (new URL(status).pathname !== "/api/browser/wechat/read/" + token || retryAddress !== status) {
            fail("The new saved-view task is unavailable. Try loading this view again.", true);
            return false;
        }
        statusUrl = root.dataset.statusUrl = status;
        retryUrl = root.dataset.retryUrl = retryAddress;
        root.dataset.taskId = token;
        root.dataset.generation = String(snapshot.generation);
        const previous = window.history.state;
        if (previous?.[guardKey]?.url === originalUrl) {
            const next = { ...previous };
            delete next[guardKey];
            window.history.replaceState(next, "", originalUrl);
        }
        return true;
    }

    async function poll() {
        const run = ++pollRun;
        let outageStart;
        while (!stopped && run === pollRun && window.location.href === originalUrl
            && (keepAccountPreview || accountSearch || reads < 1_800)) {
            reads += 1;
            try {
                const { status, ok, snapshot } = await requestTask(statusUrl);
                if (stopped || run !== pollRun || window.location.href !== originalUrl) return;
                if (status === 404) {
                    retryUrl = "";
                    if (accountSearch) {
                        ready({ task_id: root.dataset.taskId, generation: Number(root.dataset.generation), expired: true });
                    } else {
                        fail("The saved-view task expired. Try loading this view again.", true);
                    }
                    return;
                }
                if (!ok) throw new Error("The saved-view status is unavailable.");
                if (snapshot.task_id !== root.dataset.taskId || snapshot.generation !== Number(root.dataset.generation)) {
                    fail("The saved-view task changed. Try loading this view again.");
                    return;
                }
                if (snapshot.state === "succeeded") { ready(snapshot); return; }
                if ((signedAccountPreview || canFollowOnce) && snapshot.state === "failed"
                    && snapshot.reason === "source_generation_changed" && retryUrl) {
                    if (!canReloadCurrentView()) return;
                    canFollowOnce = false;
                    if (conversation && copy) copy.textContent = "Saved records changed. Checking this conversation again.";
                    if (!await subscribeToCurrentSource(run)) return;
                } else if (snapshot.state !== "running") {
                    fail(snapshot.message || "Saved records could not be checked. Try again.",
                        keepAccountPreview && snapshot.state === "failed");
                    return;
                }
                outageStart = undefined;
            } catch (_) {
                if (stopped || run !== pollRun || window.location.href !== originalUrl) return;
                outageStart ??= Date.now();
                if (Date.now() - outageStart >= statusOutageLimit) {
                    fail("Lost contact with the local service. Try loading this view again.", true);
                    return;
                }
            }
            await wait(reads < 4 ? 250 : reads < 1_800 ? 1_000 : 5_000);
        }
        if (run !== pollRun) return;
        if (!stopped && window.location.href === originalUrl) fail("Saved records are still being checked. Try loading this view again.", true);
    }

    retry?.addEventListener("click", async () => {
        if (retry.disabled || accountRefreshIsRunning()) return;
        retry.disabled = true;
        try {
            if (retryUrl) {
                await requestTask(retryUrl, "POST");
            }
            if (accountRefreshIsRunning()) return;
            if (!canReloadCurrentView()) {
                retry.disabled = false;
                return;
            }
            const previous = window.history.state;
            if (previous && typeof previous === "object") {
                const next = { ...previous };
                delete next[guardKey];
                window.history.replaceState(next, "", originalUrl);
            }
            stopped = true;
            window.location.reload();
        } catch (_) {
            retry.disabled = accountRefreshIsRunning();
            fail("The local service is unavailable. Try again shortly.", true);
        }
    });
    window.addEventListener("pagehide", () => { stopped = true; pollRun += 1; });
    window.addEventListener("wechat:account-refresh-settled", () => {
        if (!deferredReady) return;
        const snapshot = deferredReady;
        deferredReady = null;
        ready(snapshot);
    });
    window.addEventListener("pageshow", (event) => {
        if (!event.persisted || window.location.href !== originalUrl) return;
        stopped = false;
        if (resumable) poll();
    });
    // Older documents can report failure before the first poll. Only the task
    // status identifies a source change that permits another conversation read.
    if (root.dataset.state === "failed" && conversation && canFollowOnce && statusUrl && retryUrl) {
        root.dataset.state = "running";
        if (title) title.hidden = true;
        if (retry) retry.hidden = true;
        resumable = true;
    }
    if (root.dataset.state === "failed" || !statusUrl) {
        fail(copy?.textContent || "Try loading this view again.", keepAccountPreview);
    }
    else poll();
})();
