/* Code version: v1.22.1-codex.0 */

(function initializeMessagingDisclosures() {
    "use strict";

    const recallFilter = document.querySelector("[data-wechat-recalled-only]");
    if (recallFilter) {
        recallFilter.addEventListener("change", () => {
            const target = new URL(window.location.href);
            const params = target.searchParams;
            const returnPage = recallFilter.dataset.wechatRecalledOnly;
            target.hash = "";
            for (const name of ["live_after", "live_stay", "refresh", "roster_result", "roster_snapshot"]) {
                params.delete(name);
            }
            if (recallFilter.checked) {
                params.set("recalled_only", "1");
                params.set("recall_from", returnPage);
                params.set("page", "1");
            } else {
                params.delete("recalled_only");
                params.delete("recall_from");
                params.set("page", returnPage);
            }
            window.location.assign(target.href);
        });
        recallFilter.form?.addEventListener("formdata", ({ formData }) => {
            if (!formData.has("session")) {
                formData.delete("recalled_only");
                formData.delete("recall_from");
            }
        });
        window.addEventListener("pageshow", (event) => {
            if (event.persisted) recallFilter.checked = recallFilter.defaultChecked;
        });
        // A large transcript can paint before this deferred script is ready.
        document.querySelector("[data-wechat-initial-recall]")?.remove();
        recallFilter.checked = recallFilter.defaultChecked;
        recallFilter.disabled = false;
    }

    document.querySelectorAll("[data-wechat-resource-reveal]").forEach((button) => {
        const feedback = button.closest(".wechat-resource")?.querySelector("[data-wechat-resource-feedback]");
        if (!feedback) return;
        const initialFeedback = feedback.textContent;
        let showingFeedback = false;
        button.addEventListener("click", async () => {
            if (showingFeedback) {
                // Dismiss the result without repeating the Finder action.
                feedback.textContent = initialFeedback;
                showingFeedback = false;
                return;
            }
            const restoreFocus = document.activeElement === button;
            button.disabled = true;
            try {
                const response = await fetch(button.dataset.wechatResourceReveal, {
                    method: "POST",
                    headers: { Accept: "application/json", "Content-Type": "application/json" },
                    body: "{}",
                });
                const result = await response.json();
                if (!response.ok) throw new Error(result.error || "Unable to open Finder.");
                feedback.textContent = result.target_kind === "folder"
                    ? "Folder shown in Finder" : "File shown in Finder";
            } catch (error) {
                feedback.textContent = error instanceof Error ? error.message : "Unable to open Finder.";
            } finally {
                showingFeedback = true;
                button.disabled = false;
                if (restoreFocus && document.activeElement === document.body) {
                    button.focus({ preventScroll: true });
                }
            }
        });
    });
    const systemRows = Array.from(document.querySelectorAll(".wechat-system-message-row"));
    const timestampRows = Array.from(document.querySelectorAll(".wechat-message-row"), (row) => {
        const card = row.querySelector(":scope > .wechat-message");
        const provenance = card?.querySelector(":scope > .wechat-provenance");
        const summary = provenance?.querySelector(":scope > summary");
        const time = summary?.querySelector(":scope > .wechat-message-header > time");
        if (!time) return null;
        // Keep the original baseline and intrinsic bubble width after detaching the clock.
        const slot = document.createElement("span");
        slot.className = "wechat-time-slot";
        slot.setAttribute("aria-hidden", "true");
        slot.textContent = time.textContent;
        time.before(slot);
        time.classList.add("wechat-message-time");
        row.append(time);
        const continued = card.dataset.wechatShowSender === "false";
        if (continued) {
            card.classList.add("wechat-message--run-continued");
            row.classList.add("wechat-message-row--run-continued");
        }
        const forwarded = card.querySelector(":scope > .wechat-forwarded");
        return { row, card, provenance, summary, time, slot, continued, forwarded };
    }).filter(Boolean);
    const timestampLevels = [];
    timestampRows.forEach((entry) => {
        let depth = 0;
        let ancestor = entry.row.parentElement?.closest(".wechat-message-row");
        while (ancestor) {
            depth += 1;
            ancestor = ancestor.parentElement?.closest(".wechat-message-row");
        }
        (timestampLevels[depth] ||= []).push(entry);
    });
    const naturalWidths = new WeakMap();
    let naturalRevision = 0;

    function hasDisclosureMotion(card) {
        return card.closest("details[data-collapse-motion]")
            || card.querySelector("details[data-collapse-motion]");
    }

    function writeTimeStyle(element, property, value) {
        if (element.style.getPropertyValue(property) !== value) {
            element.style.setProperty(property, value);
        }
    }

    function alignMagneticBubbles(levels = timestampLevels) {
        levels.forEach((level) => {
            const entries = level.flatMap(({ row, card, provenance, time, forwarded }) => {
                if (provenance.hasAttribute("data-collapse-motion")
                    || row.closest("details:not([open])") || !row.getClientRects().length) return [];
                const bounds = row.getBoundingClientRect();
                const logicalWidth = parseFloat(getComputedStyle(row).width) || bounds.width;
                if (logicalWidth <= 0 || bounds.width <= 0) return [];
                const scale = bounds.width / logicalWidth;
                const key = `${naturalRevision}:${logicalWidth.toFixed(3)}`;
                const natural = naturalWidths.get(card);
                return [{ row, card, time, forwarded, bounds, scale, key, natural,
                    measure: !natural || natural.key !== key }];
            });
            const measuring = entries.filter((entry) => entry.measure);
            // Equal-depth cards cannot contain each other. Batch their measurement
            // styles so a width spring does not force a layout for every message.
            measuring.forEach(({ card }) => card.classList.add("wechat-message--time-measuring"));
            measuring.forEach((entry) => {
                entry.natural = { key: entry.key,
                    width: entry.card.getBoundingClientRect().width / entry.scale };
                naturalWidths.set(entry.card, entry.natural);
            });
            measuring.forEach(({ card }) => card.classList.remove("wechat-message--time-measuring"));
            const updates = entries.map(({ row, card, time, forwarded, bounds, scale, natural }) => {
                const style = getComputedStyle(card);
                const inset = parseFloat(style.paddingRight) + parseFloat(style.borderRightWidth);
                const rail = clockRailRight(row);
                const clockLeft = rail - time.getBoundingClientRect().width;
                const sent = card.dataset.wechatDirection === "sent";
                const naturalRight = sent ? bounds.right : bounds.left + natural.width * scale;
                const contained = card.classList.contains("wechat-message--time-contained");
                const gap = Math.max(12, inset) * scale;
                const overhang = Math.max(0, rail + inset * scale - bounds.right) / scale;
                const motion = hasDisclosureMotion(card);
                let contain = sent ? overhang > 0.5 : clockLeft - naturalRight <= gap * (contained ? 2 : 1);
                // An open forward fills the row itself. Keep its compact endpoint
                // measurable instead of locking the width during the spring.
                if (!forwarded?.open && motion
                    && (contained || !sent && clockLeft - card.getBoundingClientRect().right <= gap)) {
                    contain = true;
                }
                return { card, contain, overhang, width: sent ? natural.width + overhang
                    : (rail + inset * scale - bounds.left) / scale };
            });
            updates.forEach(({ card, contain, width, overhang }) => {
                if (contain) {
                    writeTimeStyle(card, "--wechat-time-contained-width", `${width.toFixed(3)}px`);
                    writeTimeStyle(card, "--wechat-time-overhang", `${overhang.toFixed(3)}px`);
                }
                card.classList.toggle("wechat-message--time-contained", contain);
            });
        });
    }

    function clockRailRight(row) {
        let anchor = row;
        let parent = anchor.parentElement?.closest(".wechat-message-row");
        while (parent) {
            anchor = parent;
            parent = anchor.parentElement?.closest(".wechat-message-row");
        }
        const bounds = anchor.getBoundingClientRect();
        const height = parseFloat(getComputedStyle(anchor).height);
        const scale = height > 0 ? bounds.height / height : 1;
        const card = anchor.querySelector(":scope > .wechat-message")
            || row.closest("[data-chat-scrollport]")?.querySelector(":scope > .wechat-message-row > .wechat-message");
        const style = card ? getComputedStyle(card) : null;
        const inset = style ? parseFloat(style.paddingRight) + parseFloat(style.borderRightWidth) : 12;
        return bounds.right - inset * scale;
    }

    function alignTimestamps() {
        alignMagneticBubbles();
        const positions = timestampRows.map(({ row, card, provenance, summary, time, slot, continued, forwarded }) => {
            // A closed forwarded disclosure has no usable layout until it becomes visible.
            if (row.closest("details:not([open])") || !row.getClientRects().length) return null;
            const bounds = row.getBoundingClientRect();
            const height = parseFloat(getComputedStyle(row).height);
            const scale = height > 0 ? bounds.height / height : 1;
            const style = getComputedStyle(card);
            const clearance = parseFloat(row.style.getPropertyValue("--wechat-run-time-clearance")) || 0;
            const cardBox = card.getBoundingClientRect();
            const clockBox = time.getBoundingClientRect();
            const clockHeight = clockBox.height / scale;
            const targetOutset = continued
                ? Math.max(0, (summary.getBoundingClientRect().height / scale - clockHeight) / 2)
                : 0;
            // Every embedded level shares the outer message rail without moving its baseline.
            const inset = (bounds.right - clockRailRight(row)) / scale;
            const top = continued
                ? (cardBox.top - bounds.top) / scale + parseFloat(style.borderTopWidth)
                    + parseFloat(style.paddingTop)
                : (slot.getBoundingClientRect().top - bounds.top) / scale;
            const clockLeft = bounds.right - (inset + clockBox.width / scale) * scale;
            const clockBottom = bounds.top + (top + clockHeight + targetOutset) * scale;
            // Keep the clock on its rail while the moving bubble edge crosses it.
            const clockEdgeGap = Math.max(clockLeft - cardBox.right, cardBox.right - (clockLeft + clockBox.width));
            const opacity = provenance.hasAttribute("data-collapse-motion")
                || forwarded?.hasAttribute("data-collapse-motion")
                ? Math.max(0, Math.min(1, clockEdgeGap / (8 * scale))) : 1;
            let overlaps = false;
            if (continued) {
                card.querySelectorAll(":scope > .wechat-message-text, :scope > .wechat-message-quote > p, :scope > .wechat-resource, :scope > .wechat-provenance[open] > .ui-collapse-body, :scope > .wechat-forwarded > summary").forEach((content) => {
                    const range = document.createRange();
                    range.selectNodeContents(content);
                    const rectangles = content.matches(".wechat-resource, .ui-collapse-body, summary")
                        ? [content.getBoundingClientRect()] : Array.from(range.getClientRects());
                    overlaps ||= rectangles.some((box) => box.width > 0 && box.right > clockLeft - 4 * scale
                        && box.top - clearance * scale < clockBottom);
                });
            }
            return {
                top,
                inset,
                clockWidth: clockBox.width / scale,
                clockHeight,
                opacity,
                // The centered source target retains its hit area without reserving a full header.
                clearance: overlaps ? clockHeight + Math.max(4, targetOutset + 1) : 0,
            };
        });
        timestampRows.forEach(({ row, continued }, index) => {
            if (!positions[index]) return;
            const values = {
                "--wechat-time-top": `${positions[index].top}px`,
                "--wechat-time-inset": `${positions[index].inset}px`,
                "--wechat-clock-opacity": String(positions[index].opacity),
                ...(continued ? {
                    "--wechat-run-clock-width": `${positions[index].clockWidth}px`,
                    "--wechat-run-clock-height": `${positions[index].clockHeight}px`,
                    "--wechat-run-time-clearance": `${positions[index].clearance}px`,
                } : {}),
            };
            Object.entries(values).forEach(([property, value]) => {
                if (row.style.getPropertyValue(property) !== value) {
                    row.style.setProperty(property, value);
                }
            });
        });
        // System-only embedded transcripts also retain the same outer rail.
        systemRows.forEach((row) => {
            if (row.closest("details:not([open])") || !row.getClientRects().length) return;
            const bounds = row.getBoundingClientRect();
            const height = parseFloat(getComputedStyle(row).height);
            const scale = height > 0 ? bounds.height / height : 1;
            const inset = `${(bounds.right - clockRailRight(row)) / scale}px`;
            if (row.style.getPropertyValue("--wechat-time-inset") !== inset) {
                row.style.setProperty("--wechat-time-inset", inset);
            }
        });
    }

    if (typeof ResizeObserver === "function") {
        // Width springs and wrapping names can move the original baseline before paint.
        const observer = new ResizeObserver((entries) => {
            entries.forEach(({ target }) => {
                const card = target.closest(".wechat-message");
                if (card && !hasDisclosureMotion(card)) naturalWidths.delete(card);
            });
            alignTimestamps();
        });
        timestampRows.forEach(({ row, card, summary }) => {
            [row, card, summary].forEach((element) => observer.observe(element));
        });
        systemRows.forEach((row) => observer.observe(row));
    }
    function refreshNaturalWidths() {
        naturalRevision += 1;
        alignTimestamps();
    }
    if (typeof MutationObserver === "function") {
        const resources = document.querySelector("[data-wechat-resources]");
        if (resources) new MutationObserver(refreshNaturalWidths).observe(resources, {
            subtree: true, childList: true, characterData: true,
            attributes: true, attributeFilter: ["open", "data-collapse-motion"],
        });
    }
    window.addEventListener("resize", refreshNaturalWidths);
    document.fonts?.ready?.then(refreshNaturalWidths).catch(() => {});
    document.fonts?.addEventListener("loadingdone", refreshNaturalWidths);
    alignTimestamps();

    function prepareMembershipHistory(table) {
        const body = table.parentElement;
        const count = table.tBodies[0]?.rows.length;
        if (!count) return;
        body.tabIndex = 0;
        body.setAttribute("role", "region");
        body.setAttribute("aria-label", "Membership records");

        // Keep the source guidance accessible without pushing the newest rows out of view.
        const notes = document.createElement("details");
        notes.className = "ui-collapse wechat-membership-notes";
        const summary = document.createElement("summary");
        const overview = document.createElement("span");
        overview.textContent = count.toLocaleString("en-US") + (count === 1 ? " record" : " records");
        const latest = body.querySelector(".wechat-group-roster > p:has(> time)");
        if (latest) {
            overview.append(" · ", ...latest.childNodes);
            latest.remove();
        }
        const label = document.createElement("span");
        label.textContent = "About";
        summary.append(overview, label);
        const guidance = document.createElement("div");
        guidance.className = "ui-collapse-body";
        guidance.append(...body.querySelectorAll(":scope > .wechat-group-roster, :scope > .wechat-source-note"));
        notes.append(summary, guidance);
        notes.open = window.location.hash === "#wechat_group_roster"
            || Boolean(guidance.querySelector('[role="status"], [data-wechat-group-roster="invalid"]'));
        table.before(notes);

        // On short screens, reveal the panel within the conversation without scrolling the transcript.
        const history = body.parentElement;
        const resources = history.parentElement;
        history.addEventListener("toggle", async () => {
            if (!history.open) return;
            await Promise.allSettled(history.getAnimations().map(animation => animation.finished));
            if (!history.open) return;
            const panel = history.getBoundingClientRect();
            const area = resources.getBoundingClientRect();
            const offset = Math.min(panel.bottom - area.bottom, panel.top - area.top);
            if (offset > 0) resources.scrollTop += Math.ceil(offset);
        });
    }

    document.querySelectorAll(".wechat-group-membership-history-table").forEach(prepareMembershipHistory);

    const messageWidthTarget = (details) => details.parentElement.matches(".wechat-message")
        ? details.parentElement : null;
    window.SharedDisclosureMotion?.enhance(document, {
        selector: ".wechat-message > details.wechat-provenance",
        widthTarget: messageWidthTarget,
        beforeMeasure: (details) => {
            const entry = timestampRows.find(({ provenance }) => provenance === details);
            if (!entry) return;
            // Read the target state's compact or contained width before the animation owns it.
            naturalWidths.delete(entry.card);
            alignMagneticBubbles([[entry]]);
        },
    });
    window.SharedDisclosureMotion?.enhance(document, {
        selector: "details.wechat-forwarded, details.wechat-group-name-history, details.wechat-group-membership-history, details.wechat-membership-notes",
        widthTarget: messageWidthTarget,
    });
    document.querySelectorAll(".wechat-message").forEach((card) => {
        const provenance = card.querySelector(":scope > .wechat-provenance");
        const summary = provenance?.querySelector(":scope > summary");
        if (!summary) return;
        card.addEventListener("click", (event) => {
            const target = event.target;
            if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey
                || event.altKey || event.shiftKey || !(target instanceof Element)
                || target.closest(".wechat-message") !== card
                || target.closest("summary, a, button, input, select, textarea, label, [contenteditable], [role='button'], [role='link']")) return;
            const details = target.closest("details");
            if (details && card.contains(details) && details !== provenance) return;
            const selection = window.getSelection();
            if (selection && !selection.isCollapsed && selection.rangeCount
                && selection.getRangeAt(0).intersectsNode(card)) return;
            // Passive metadata remains part of this card's reversible disclosure.
            summary.click();
        });
    });
    document.querySelectorAll("[data-wechat-forwarded]").forEach((details) => {
        details.addEventListener("toggle", () => {
            alignTimestamps();
            window.requestAnimationFrame(alignTimestamps);
        });
    });
    let anchorGeneration = 0;
    function revealForwardedSource() {
        const generation = ++anchorGeneration;
        let identifier;
        try {
            identifier = decodeURIComponent(window.location.hash.slice(1));
        } catch (_) {
            return;
        }
        if (!/^wechat_message_[a-f0-9]{64}(?:_quote|_forwarded_[1-9][0-9]*)*$/.test(identifier)) return;
        let target = document.getElementById(identifier);
        if (!target && document.querySelector('[data-wechat-event-projection="true"]')) {
            // A saved source fragment can refer to a page compacted by source grouping.
            window.location.replace(`/browser/wechat/messages/${identifier.slice("wechat_message_".length)}`);
            return;
        }
        if (target?.hasAttribute("data-wechat-source-alias")) {
            target = target.closest("article.wechat-message");
        }
        if (!target?.closest("[data-wechat-resources] [data-chat-scrollport]")) return;
        let disclosure = target.parentElement?.closest("details[data-wechat-forwarded]");
        while (disclosure) {
            // Source navigation needs final geometry, including an interrupted close.
            if (window.SharedDisclosureMotion?.setOpen) {
                window.SharedDisclosureMotion.setOpen(disclosure, true);
            } else {
                disclosure.open = true;
            }
            disclosure = disclosure.parentElement?.closest("details[data-wechat-forwarded]");
        }
        const position = () => {
            if (generation !== anchorGeneration || !target.isConnected) return;
            alignTimestamps();
            target.scrollIntoView({ block: "center", behavior: "instant" });
        };
        // Reveal only the source ancestors; provenance and sibling transcripts stay closed.
        alignTimestamps();
        window.requestAnimationFrame(() => window.requestAnimationFrame(position));
        document.fonts?.ready?.then(position).catch(() => {});
    }
    window.addEventListener("hashchange", revealForwardedSource);
    revealForwardedSource();
}());
