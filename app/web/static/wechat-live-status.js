/* Code version: v1.2.1-codex.0 */

(function observeWechatLiveStatus() {
    "use strict";

    const marker = document.querySelector("[data-wechat-live-status-url]");
    if (!marker) return;
    const button = marker.closest("button");
    const originalTitle = button.title;
    const descriptions = {
        live: "Live capture is up to date for this account.",
        catching_up: "Live capture is catching up.",
        paused: "Live capture is paused.",
        unavailable: "Live capture is unavailable.",
    };
    let timer;
    let controller;

    function show(state, changed = false) {
        marker.hidden = state !== "live";
        let description = descriptions[state] || descriptions.unavailable;
        if (button.hasAttribute("data-wechat-conversation-refresh") && state === "live") {
            if (changed) description += " This chat has updates.";
            description += " Refresh syncs recent messages and recalls first, then checks the full history in the background.";
        }
        button.setAttribute("aria-description", description);
        if (!button.hasAttribute("aria-busy")) {
            button.title = state === "unavailable" ? originalTitle : originalTitle + " · " + description;
        }
    }

    function stop() {
        window.clearTimeout(timer);
        controller?.abort();
        controller = null;
        show("unavailable");
    }

    async function check() {
        if (document.hidden || controller) return;
        const request = new AbortController();
        controller = request;
        let delay = 10_000;
        const deadline = window.setTimeout(() => request.abort(), 4_000);
        try {
            const response = await fetch(marker.dataset.wechatLiveStatusUrl, {
                cache: "no-store", signal: request.signal, headers: { Accept: "application/json" },
            });
            const status = response.ok ? await response.json() : { state: "unavailable" };
            if (status.state === "catching_up") delay = 1_000;
            if (controller === request) show(status.state, status.updates === true);
        } catch {
            if (controller === request) show("unavailable");
        } finally {
            window.clearTimeout(deadline);
            if (controller === request) {
                controller = null;
                timer = window.setTimeout(check, delay);
            }
        }
    }

    function resume() {
        window.clearTimeout(timer);
        if (document.hidden) stop();
        else check();
    }

    document.addEventListener("visibilitychange", resume);
    window.addEventListener("pagehide", stop);
    window.addEventListener("pageshow", (event) => {
        if (event.persisted) resume();
    });
    check();
})();
