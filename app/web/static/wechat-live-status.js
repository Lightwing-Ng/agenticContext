/* Code version: v1.0.0-codex.0 */

(function observeWechatLiveStatus() {
    "use strict";

    const marker = document.querySelector("[data-wechat-live-status-url]");
    if (!marker) return;
    const button = marker.closest("button");
    const originalTitle = button.title;
    const descriptions = {
        live: "Live capture is up to date.",
        catching_up: "Live capture is catching up.",
        paused: "Live capture is paused.",
        unavailable: "Live capture is unavailable.",
    };
    let timer;
    let controller;

    function show(state) {
        marker.hidden = state !== "live";
        const description = descriptions[state] || descriptions.unavailable;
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
        const deadline = window.setTimeout(() => request.abort(), 4_000);
        try {
            const response = await fetch(marker.dataset.wechatLiveStatusUrl, {
                cache: "no-store", signal: request.signal, headers: { Accept: "application/json" },
            });
            const state = response.ok ? (await response.json()).state : "unavailable";
            if (controller === request) show(state);
        } catch {
            if (controller === request) show("unavailable");
        } finally {
            window.clearTimeout(deadline);
            if (controller === request) {
                controller = null;
                timer = window.setTimeout(check, 10_000);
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
