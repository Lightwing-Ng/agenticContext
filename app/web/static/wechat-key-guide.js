/* Code version: v1.1.3-codex.0 */

(function initializeWechatKeyGuide() {
    "use strict";

    const dialog = document.querySelector("[data-wechat-key-guide]");
    const trigger = document.querySelector("[data-wechat-key-guide-open]");
    if (!(dialog instanceof HTMLDialogElement) || !(trigger instanceof HTMLButtonElement)) return;

    const find = (name) => dialog.querySelector(`[data-wechat-key-guide-${name}]`);
    const panels = [...dialog.querySelectorAll("[data-wechat-key-guide-panel]")];
    const progress = find("progress");
    const back = find("back");
    const choose = find("choose");
    const sourceCheck = find("source-check");
    const keyCheck = find("check");
    const returnButton = find("return");
    const status = find("status");
    const sourceStatus = find("source-status");
    const details = find("existing");
    const command = find("command");
    const copyButton = find("copy");
    const account = dialog.dataset.accountId || "";
    const seenKey = `agenticContextWechatKeyGuideV1:${account || "overview"}`;
    const safeComponent = /^[A-Za-z0-9_][A-Za-z0-9_.-]{0,151}$/;
    const sourceMessages = {
        "source-missing": "No local message databases were found for this account. Sign in to the matching account in Mac WeChat, open a chat, and try again.",
        "source-ambiguous": "More than one local database directory matches this account. Key setup needs a single matching directory.",
    };
    let step = 0;
    let requestController;
    let returnFocus = trigger;
    let chooseAccountOnClose = false;
    let locallySeen = false;

    function wasSeen() {
        if (locallySeen) return true;
        try {
            if (localStorage.getItem(seenKey) === "seen") return true;
        } catch (_) { /* Fall back to this tab when persistent storage is blocked. */ }
        try { return sessionStorage.getItem(seenKey) === "seen"; } catch (_) { return false; }
    }

    function markSeen() {
        locallySeen = true;
        try { localStorage.setItem(seenKey, "seen"); } catch (_) {
            try { sessionStorage.setItem(seenKey, "seen"); } catch (_) { /* Storage may be disabled. */ }
        }
    }

    function setStatus(element, text) {
        element.textContent = text;
        element.hidden = !text;
    }

    function showStep(index, focus = true) {
        step = index;
        panels.forEach((panel, current) => { panel.hidden = current !== step; });
        progress.textContent = `Step ${step + 1} of ${panels.length} · ${panels[step].dataset.stepTitle}`;
        choose.hidden = step !== 0;
        back.hidden = step !== 1;
        sourceCheck.hidden = step !== 0 || !account;
        keyCheck.hidden = step !== 1;
        returnButton.hidden = step !== 2;
        copyButton.hidden = step !== 1 || !details.open;
        dialog.querySelector(".wechat-key-guide-body").scrollTop = 0;
        if (focus) panels[step].querySelector("h3").focus({ preventScroll: true });
    }

    function openGuide() {
        if (dialog.open) return;
        returnFocus = document.activeElement instanceof HTMLElement && document.activeElement !== document.body
            ? document.activeElement : trigger;
        setStatus(sourceStatus, "");
        setStatus(status, "");
        command.textContent = "";
        details.open = false;
        copyButton.textContent = "Copy import command";
        showStep(0, false);
        dialog.showModal();
        markSeen();
        dialog.querySelector("[data-wechat-key-guide-close]").focus({ preventScroll: true });
    }

    function cancelCheck() {
        requestController?.abort();
        requestController = undefined;
        for (const button of [sourceCheck, keyCheck]) {
            button.disabled = false;
            button.removeAttribute("aria-busy");
        }
    }

    trigger.addEventListener("click", openGuide);
    dialog.querySelectorAll("[data-wechat-key-guide-close]").forEach((button) => {
        button.addEventListener("click", () => dialog.close());
    });
    dialog.addEventListener("close", () => {
        // The native close event is queued. A newer dialog or an explicit
        // keyboard focus move may already own the next interaction.
        if (dialog.open) return;
        cancelCheck();
        if (chooseAccountOnClose) {
            chooseAccountOnClose = false;
            window.setSidebarOpen?.(true);
            const select = document.getElementById("browser_wechat_account");
            const picker = select?.closest("[data-browser-filter-select]")
                ?.querySelector("[data-browser-filter-select-trigger]") || select;
            if (picker && !picker.closest("[inert]")) {
                const previousFocus = document.activeElement;
                const deadline = performance.now() + 1000;
                function focusWhenVisible() {
                    if (dialog.open || document.activeElement !== previousFocus || picker.closest("[inert]")) return;
                    if (getComputedStyle(picker).visibility === "visible") {
                        picker.focus();
                    } else if (performance.now() < deadline) {
                        window.requestAnimationFrame(focusWhenVisible);
                    } else {
                        document.getElementById("sidebar_toggle")?.focus();
                    }
                }
                focusWhenVisible();
                return;
            }
        }
        const active = document.activeElement;
        if (active && active !== document.body && !dialog.contains(active)) return;
        if (returnFocus.isConnected && !returnFocus.closest("[inert]")) returnFocus.focus({ preventScroll: true });
        else trigger.focus({ preventScroll: true });
    });
    dialog.addEventListener("keydown", (event) => {
        if (event.key !== "Tab") return;
        const controls = [...dialog.querySelectorAll("button:not(:disabled), a[href], summary, [tabindex='0']")]
            .filter((node) => node.getClientRects().length
                && (!node.closest("details:not([open])") || node.matches("summary")));
        const first = controls[0];
        const last = controls.at(-1);
        if (event.shiftKey && document.activeElement === first) {
            event.preventDefault();
            last?.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
            event.preventDefault();
            first?.focus();
        }
    });
    choose.addEventListener("click", () => {
        chooseAccountOnClose = true;
        dialog.close();
    });
    back.addEventListener("click", () => {
        cancelCheck();
        setStatus(status, "");
        details.open = false;
        copyButton.textContent = "Copy import command";
        showStep(0);
    });
    details.addEventListener("toggle", () => {
        copyButton.hidden = step !== 1 || !details.open;
    });
    copyButton.addEventListener("click", async () => {
        try {
            await navigator.clipboard.writeText(command.textContent);
            copyButton.textContent = "Copied";
        } catch (_) {
            setStatus(status, "Copy is unavailable. Select and copy the command above.");
        }
    });
    returnButton.addEventListener("click", () => window.location.reload());

    async function runCheck(kind, button, feedback, onResult) {
        if (!account || requestController) return;
        const controller = new AbortController();
        requestController = controller;
        const timeout = window.setTimeout(() => controller.abort(), 10_000);
        button.disabled = true;
        button.setAttribute("aria-busy", "true");
        setStatus(feedback, kind === "source" ? "Looking for local message databases…" : "Checking the local key configuration…");
        try {
            const url = new URL(dialog.dataset.statusUrl, window.location.href);
            url.searchParams.set("account_id", account);
            if (kind === "source") url.searchParams.set("check", "source");
            const response = await fetch(url, {
                cache: "no-store", redirect: "error", headers: { Accept: "application/json" }, signal: controller.signal,
            });
            if (!response.ok) throw new Error("Setup check failed.");
            const result = await response.json();
            if (requestController !== controller || !dialog.open) return;
            if (result.account_id !== account) throw new Error("Setup account changed.");
            onResult(result);
        } catch (_) {
            if (requestController === controller && dialog.open) {
                setStatus(feedback, "This check is unavailable. Try again.");
            }
        } finally {
            window.clearTimeout(timeout);
            if (requestController === controller) cancelCheck();
        }
    }

    sourceCheck.addEventListener("click", () => runCheck("source", sourceCheck, sourceStatus, (result) => {
        if (result.status === "source-ready" && typeof result.directory === "string"
            && safeComponent.test(result.directory) && safeComponent.test(account)) {
            command.textContent = `python3 scripts/import_wechat_mac_database_key.py --account ${account} --directory ${result.directory} --apply`;
            setStatus(sourceStatus, "");
            showStep(1);
        } else {
            setStatus(sourceStatus, Object.hasOwn(sourceMessages, result.status)
                ? sourceMessages[result.status] : "This check is unavailable. Try again.");
        }
    }));
    keyCheck.addEventListener("click", () => runCheck("keys", keyCheck, status, (result) => {
        if (result.status === "configured") {
            dialog.dataset.setupStatus = result.status;
            showStep(2);
        } else if (result.status === "missing") {
            setStatus(status, "No saved keys were found for this account. If you have a key, use the local import below. First-time key acquisition is unavailable here.");
        } else {
            setStatus(status, "This check is unavailable. Try again.");
        }
    }));

    if (dialog.dataset.setupStatus === "missing" && !wasSeen()
        && !document.querySelector("dialog[open], #cache_wait_modal:not([hidden])")
        && !document.querySelector('[data-wechat-account-refresh][aria-busy="true"], [data-wechat-conversation-refresh][aria-busy="true"]')) {
        openGuide();
    }
})();
