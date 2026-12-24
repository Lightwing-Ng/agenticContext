/* Code version: v1.3.0-codex.0 */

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

(function observeWechatRecalls() {
    "use strict";

    const panel = document.querySelector("[data-wechat-recalls-url]");
    if (!panel) return;
    const total = panel.querySelector("[data-recall-total]");
    const warning = panel.querySelector("[data-recall-warning]");
    const counts = panel.querySelectorAll("[data-recall-count]");
    const coverage = panel.querySelector("[data-recall-coverage]");
    const gaps = panel.querySelector("[data-recall-gaps]");
    const number = new Intl.NumberFormat("en-US");
    const stamp = (value) => window.APP_DATES.dateTime(value * 1000, { seconds: false });
    let timer;
    let controller;

    function render(data) {
        if (!data) {
            panel.hidden = true;
            return;
        }
        const fields = ["notices", "paired", "shards", "gap_records", "affected_shards", "undated_gaps",
            ...Array.from(counts, (node) => node.dataset.recallCount)];
        if (fields.some((key) => !Number.isSafeInteger(data[key]) || data[key] < 0)) {
            throw new Error("Invalid recall totals");
        }
        total.textContent = `· ${number.format(data.paired)} of ${number.format(data.notices)} matched`;
        for (const field of counts) field.textContent = number.format(data[field.dataset.recallCount]);
        coverage.textContent = data.started_at ? `Tracking since ${stamp(data.started_at)}` : "Start time unavailable";
        warning.hidden = data.gap_records === 0;
        const affected = number.format(data.affected_shards);
        const sources = number.format(data.shards);
        const latest = data.last_gap_at ? ` Last detected ${stamp(data.last_gap_at)}.` : "";
        const older = data.undated_gaps ? " Older records lack exact times." : "";
        gaps.textContent = data.gap_records
            ? `Possible gaps in ${affected} of ${sources} local databases. `
                + `${number.format(data.gap_records)} recorded interruptions or uncertain reads.${latest}${older} `
                + "These counts cannot tell how many messages were missed."
            : "No gaps recorded. Messages missed before capture started are unknown.";
        panel.hidden = false;
    }

    function stop() {
        window.clearTimeout(timer);
        controller?.abort();
        controller = null;
    }

    async function update() {
        stop();
        if (document.hidden) return;
        const request = new AbortController();
        controller = request;
        const timeout = window.setTimeout(() => request.abort(), 10_000);
        try {
            const response = await fetch(panel.dataset.wechatRecallsUrl, {
                signal: request.signal, cache: "no-store", headers: { Accept: "application/json" },
            });
            if (!response.ok) throw new Error("Recall summary unavailable");
            const result = await response.json();
            if (request === controller) render(result.summary);
        } catch {
            if (request === controller) {
                total.textContent = "· Statistics unavailable";
                panel.hidden = false;
                warning.hidden = true;
                for (const field of counts) field.textContent = "—";
                coverage.textContent = "Could not check live capture. Retrying shortly.";
                gaps.textContent = "Gap history is unavailable.";
            }
        } finally {
            window.clearTimeout(timeout);
            if (request === controller) {
                controller = null;
                timer = window.setTimeout(update, 60_000);
            }
        }
    }

    document.addEventListener("visibilitychange", update);
    window.addEventListener("pagehide", stop);
    window.addEventListener("pageshow", (event) => {
        if (event.persisted) update();
    });
    update();
})();
