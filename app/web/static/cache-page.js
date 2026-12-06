/* Code version: v1.28.1-codex.0 */

(() => {
    "use strict";

    const page = document.querySelector("[data-cache-page]");
    if (!page) return;

    const sourceKey = page.dataset.cacheSource || "cache";
    const sourceLabel = page.dataset.cacheSourceLabel || "Cache";
    const statusUrl = page.dataset.cacheStatusUrl || "";
    const progressStrategyName = page.dataset.cacheProgressStrategy || "queue";
    const statusPollIntervalMs = 3_000;
    const successfulTerminalPhases = new Set(["finished", "completed", "success"]);
    const runningMaximumFields = Object.freeze({
        "zhihu:downloaded_posts": "processed_tweets",
    });
    const numberFormatter = new Intl.NumberFormat("en-US");
    const timeZoneFormatter = new Intl.DateTimeFormat("en-US", {
        timeZoneName: "short",
    });
    const timezoneCodesByOffset = Object.freeze({
        "-480": "PST",
        "-420": "MST",
        "-360": "CST",
        "-300": "EST",
        "-240": "EDT",
        "0": "UTC",
        "60": "CET",
        "120": "EET",
        "480": "CST",
        "540": "JST",
    });

    const phaseChip = document.getElementById("phase_chip");
    const phaseValue = document.getElementById("phase_value");
    const startButton = document.getElementById("start_button");
    const stopButton = document.getElementById("stop_button");
    const cacheActionRow = document.querySelector("[data-cache-action-row]");
    const startAction = document.querySelector(".sidebar-form-start");
    const stopAction = document.querySelector(".sidebar-form-stop");
    const browserSessionPanel = document.querySelector("[data-browser-session-panel]");
    const statusProgress = document.getElementById("status_progress");
    const statusProgressAudit = document.getElementById("status_progress_audit");
    const statusProgressFill = document.getElementById("status_progress_fill");
    const statusProgressValue = document.getElementById("status_progress_value");
    const statusProgressDetail = document.getElementById("status_progress_detail");
    const progressProcessedLabel = document.querySelector("[data-progress-unit-label]");
    const cacheSourceSwitcher = document.querySelector("[data-cache-source-switcher]");
    const cacheSourceMenuItemSelector = "[data-cache-source-switcher-option], [data-youtube-cache-option]";
    const youtubeCachePanel = document.querySelector("[data-youtube-cache-panel]");
    const sectionLinks = Array.from(document.querySelectorAll("[data-section-link]"));
    const statusFields = Array.from(document.querySelectorAll("[data-status-field]"));
    const cacheContentModeControl = document.querySelector("[data-cache-content-mode]");
    const cacheContentModeStorageKey = "cachelikes:browser-content-mode:v1";

    let lastRenderedStatusSignature = "";
    let statusPollTimer = 0;
    let statusRefreshInFlight = false;
    let statusRefreshFailed = false;

    function readRememberedContentMode(fallbackMode = "text") {
        const fallback = fallbackMode === "media" ? "media" : "text";
        try {
            const rememberedMode = window.sessionStorage.getItem(cacheContentModeStorageKey);
            return rememberedMode === "media" || rememberedMode === "text" ? rememberedMode : fallback;
        } catch (_error) {
            return fallback;
        }
    }

    function syncCacheSourceSwitcherContentMode(mode) {
        if (!cacheSourceSwitcher) return;
        const normalizedMode = mode === "media" ? "media" : "text";
        cacheSourceSwitcher.dataset.cacheSourceContentMode = normalizedMode;
        cacheSourceSwitcher.querySelectorAll(cacheSourceMenuItemSelector).forEach((option) => {
            const isAvailable = normalizedMode === "media"
                || option.dataset.cacheSourceTextAvailable === "true";
            option.hidden = !isAvailable;
            if (!isAvailable) option.classList.remove("is-active");
        });
        if (normalizedMode === "text" && page.hasAttribute("data-youtube-cache-selected")) {
            setYoutubeCacheSelected(false);
        }
    }

    function syncCacheContentMode(mode) {
        if (!cacheContentModeControl) return;
        const normalizedMode = mode === "media" ? "media" : "text";
        syncCacheSourceSwitcherContentMode(normalizedMode);
        page.querySelectorAll("[data-cache-runtime-mode]").forEach((input) => {
            input.value = normalizedMode;
        });
        page.querySelectorAll("[data-chatgpt-metric-mode]").forEach((element) => {
            element.hidden = element.dataset.chatgptMetricMode !== normalizedMode;
        });
        const options = Array.from(
            cacheContentModeControl.querySelectorAll("[data-cache-content-mode-option]"),
        );
        const activeIndex = options.findIndex(
            (option) => option.dataset.cacheContentModeOption === normalizedMode,
        );
        cacheContentModeControl.dataset.segmentedActiveIndex = String(Math.max(activeIndex, 0));
        options.forEach((option) => {
            const isActive = option.dataset.cacheContentModeOption === normalizedMode;
            option.classList.toggle("is-active", isActive);
            option.setAttribute("aria-checked", String(isActive));
        });
        window.CACHELIKES_SEGMENTED_CONTROLS?.sync(cacheContentModeControl);
    }

    function rememberCacheContentMode(mode) {
        try {
            window.sessionStorage.setItem(cacheContentModeStorageKey, mode);
        } catch (_error) {
        }
    }

    const cacheSelectionPathPattern = /^\/cache\/([^/]+)\/(text|media)\/(safari|edge|chrome)$/;

    function contentModeFromCacheUrl() {
        const match = cacheSelectionPathPattern.exec(window.location.pathname);
        return match ? match[2] : "";
    }

    function currentCacheContentMode() {
        if (page.dataset.cacheLocal === "true") return "text";
        const supportedModes = (page.dataset.cacheContentModes || "text,media").split(",");
        if (supportedModes.length === 1) return supportedModes[0];
        return contentModeFromCacheUrl()
            || cacheSourceSwitcher?.dataset.cacheSourceContentMode
            || readRememberedContentMode();
    }

    function browserFromCacheUrl() {
        const match = cacheSelectionPathPattern.exec(window.location.pathname);
        return match ? match[3] : "";
    }

    function currentCacheBrowser() {
        return browserFromCacheUrl()
            || page.dataset.cacheBrowser
            || "";
    }

    function cacheCanonicalPath(mode, browserId) {
        const source = page.dataset.cacheSource || "";
        const selectedBrowser = browserId || currentCacheBrowser();
        if (!source || page.dataset.cacheLocal === "true" || !selectedBrowser) {
            return source ? `/cache/${source}` : "";
        }
        const supportedModes = (page.dataset.cacheContentModes || "text,media").split(",");
        const requestedMode = mode === "media" ? "media" : "text";
        const normalizedMode = supportedModes.includes(requestedMode) ? requestedMode : supportedModes[0];
        return `/cache/${source}/${normalizedMode}/${selectedBrowser}`;
    }

    function syncCacheSelectionUrl(mode, browserId, { replace = false } = {}) {
        const selectedBrowser = browserId || currentCacheBrowser();
        const nextPath = cacheCanonicalPath(mode, selectedBrowser);
        if (cacheContentModeControl && selectedBrowser && sourceKey) {
            cacheContentModeControl.querySelectorAll("[data-cache-content-mode-option]").forEach((option) => {
                const optionMode = option.dataset.cacheContentModeOption === "media" ? "media" : "text";
                option.setAttribute("href", `/cache/${sourceKey}/${optionMode}/${selectedBrowser}`);
            });
        }
        if (!nextPath || window.location.pathname === nextPath) return;
        if (replace) {
            window.history.replaceState(null, "", nextPath);
        } else {
            window.history.pushState(null, "", nextPath);
        }
        page.dataset.cachePageContentMode = mode === "media" ? "media" : "text";
        if (selectedBrowser) page.dataset.cacheBrowser = selectedBrowser;
    }

    function initializeCacheContentMode() {
        if (!cacheContentModeControl) return;
        const urlMode = contentModeFromCacheUrl();
        const mode = urlMode || readRememberedContentMode(page.dataset.cachePageContentMode);
        rememberCacheContentMode(mode);
        page.dataset.cachePageContentMode = mode === "media" ? "media" : "text";
        syncCacheContentMode(mode);
        cacheContentModeControl.addEventListener("click", (event) => {
            const option = event.target.closest("[data-cache-content-mode-option]");
            if (!option || !cacheContentModeControl.contains(option)) return;
            event.preventDefault();
            const nextMode = option.dataset.cacheContentModeOption;
            rememberCacheContentMode(nextMode);
            syncCacheContentMode(nextMode);
            syncCacheSelectionUrl(nextMode, currentCacheBrowser());
            void refreshStatus();
        });
        window.addEventListener("popstate", () => {
            const poppedMode = contentModeFromCacheUrl() || readRememberedContentMode();
            rememberCacheContentMode(poppedMode);
            syncCacheContentMode(poppedMode);
            void refreshStatus();
        });
    }

    initializeCacheContentMode();

    function setTextIfChanged(element, value) {
        if (!element) return;
        const normalizedValue = String(value ?? "");
        if (element.textContent !== normalizedValue) element.textContent = normalizedValue;
    }

    function setNumericDisplayIfChanged(element, value) {
        if (!element) return;
        const normalizedValue = String(value ?? "");
        const numericDisplay = window.SHARED_NUMERIC_DISPLAY;
        if (numericDisplay?.renderNumericDisplayElement) {
            numericDisplay.renderNumericDisplayElement(element, normalizedValue);
            return;
        }
        setTextIfChanged(element, normalizedValue);
    }

    function setStatusValueIfChanged(element, value) {
        if (!element) return;
        const normalizedValue = String(value ?? "");
        if (element instanceof HTMLInputElement || element instanceof HTMLTextAreaElement) {
            if (element.value !== normalizedValue) element.value = normalizedValue;
            return;
        }
        setTextIfChanged(element, normalizedValue);
    }

    function clampPercent(value) {
        const bounded = Math.min(Math.max(Number(value) || 0, 0), 100);
        return bounded === 100 ? 100 : Math.min(99, Math.round(bounded));
    }

    function progressPercentFromCounts(processed, total) {
        if (total <= 0) return 0;
        // Decide completion from the original counts, before floating-point rounding.
        return processed >= total ? 100 : Math.min(99.99, processed / total * 100);
    }

    function formatMetricNumber(value) {
        const parsed = Number(value);
        return Number.isFinite(parsed) ? numberFormatter.format(parsed) : "0";
    }

    function formatDatetime(value) {
        const rawValue = String(value ?? "").trim();
        if (!rawValue) return "";
        const dateOnlyMatch = rawValue.match(/^(\d{4})([-/]?)(\d{2})\2(\d{2})$/);
        if (dateOnlyMatch) {
            const [, year, , month, day] = dateOnlyMatch;
            return window.APP_DATES.date(`${year}-${month}-${day}`, {
                compact: true,
                fallback: "Unknown date",
            });
        }

        const parsed = new Date(rawValue);
        if (Number.isNaN(parsed.getTime())) return "Unknown date";
        const timezoneLabel = timeZoneFormatter.formatToParts(parsed)
            .find((part) => part.type === "timeZoneName")?.value || "";
        const offsetMinutes = String(-parsed.getTimezoneOffset());
        const timezoneCode = timezoneLabel === "GMT" && offsetMinutes === "0"
            ? "UTC"
            : /^[A-Za-z]{3}$/.test(timezoneLabel)
                ? timezoneLabel.toUpperCase()
                : timezoneCodesByOffset[offsetMinutes] || "UTC";
        return `${window.APP_DATES.dateTime(parsed)} (${timezoneCode})`;
    }

    function setPhaseState(phase) {
        const normalizedPhase = String(phase || "idle");
        if (phaseChip) {
            const phaseDescription = `Cache phase: ${normalizedPhase}`;
            if (phaseChip.dataset.phase !== normalizedPhase) phaseChip.dataset.phase = normalizedPhase;
            if (phaseChip.getAttribute("aria-label") !== phaseDescription) {
                phaseChip.setAttribute("aria-label", phaseDescription);
            }
            if (phaseChip.title !== phaseDescription) phaseChip.title = phaseDescription;
        }
        setTextIfChanged(phaseValue, normalizedPhase);
        if (phaseValue && phaseValue.dataset.phase !== normalizedPhase) {
            phaseValue.dataset.phase = normalizedPhase;
        }
    }

    function updateSectionLinkState(activeId) {
        const normalizedActiveId = ["overview", sourceKey].includes(activeId)
            // Cache page anchors belong to the Cache Dock section, not a source-specific Dock item.
            ? "cache"
            : activeId;
        sectionLinks.forEach((link) => {
            link.classList.toggle("is-active", link.dataset.sectionLink === normalizedActiveId);
        });
    }

    function initializeSectionTracking() {
        const settingsDockLink = document.querySelector('[data-section-link="settings"]');
        settingsDockLink?.addEventListener("click", () => {
            if (typeof window.setSidebarOpen === "function") window.setSidebarOpen(true);
        });

        const observedSections = Array.from(document.querySelectorAll(".anchor-section"));
        if (!("IntersectionObserver" in window)) return;
        const sectionObserver = new IntersectionObserver((entries) => {
            const visibleEntry = entries
                .filter((entry) => entry.isIntersecting)
                .sort((left, right) => right.intersectionRatio - left.intersectionRatio)[0];
            if (visibleEntry) updateSectionLinkState(visibleEntry.target.id);
        }, {
            rootMargin: "-10% 0px -55% 0px",
            threshold: [0.2, 0.4, 0.6],
        });
        observedSections.forEach((section) => sectionObserver.observe(section));
    }

    function rememberYoutubeOutput(output) {
        const previous = window.history.state;
        if ((previous?.cacheYoutubeOutput ?? null) === output) return;
        try {
            window.history.replaceState({ ...previous, cacheYoutubeOutput: output }, "");
        } catch (_error) {
            // History restrictions must not prevent a source change.
        }
    }

    function setYoutubeCacheSelected(selected) {
        const youtubeOption = cacheSourceSwitcher.querySelector("[data-youtube-cache-option]");
        const providerOption = document.getElementById(`cache_source_switcher_option_${sourceKey}`);
        const selectedOption = selected ? youtubeOption : providerOption;
        const trigger = cacheSourceSwitcher.querySelector("[data-cache-source-switcher-trigger]");
        const label = selectedOption.querySelector(".trade-strategy-dropdown-text").textContent;
        const icon = selectedOption.querySelector(".cache-source-mark");
        const triggerIcon = trigger.querySelector(".cache-source-mark");
        const iconProperty = "--cache-source-mark";

        for (const option of [youtubeOption, providerOption]) {
            const isSelected = option === selectedOption;
            option.classList.toggle("is-selected", isSelected);
            option.setAttribute("aria-selected", String(isSelected));
        }
        trigger.querySelector(".trade-strategy-trigger-label").textContent = label;
        trigger.setAttribute("aria-label", `Cache source: ${label}`);
        trigger.title = label;
        triggerIcon.style.setProperty(iconProperty, icon.style.getPropertyValue(iconProperty));
        triggerIcon.classList.toggle("is-full-color", icon.classList.contains("is-full-color"));
        page.toggleAttribute("data-youtube-cache-selected", selected);
        youtubeCachePanel.hidden = !selected;
    }

    function initializeYoutubeCacheForm() {
        if (!youtubeCachePanel) return;

        const form = youtubeCachePanel.querySelector("[data-youtube-cache-form]");
        const modeControl = form.elements.namedItem("mode");
        const modeSegment = form.querySelector(".segmented-control");
        const urlInput = form.elements.namedItem("url");
        const clearUrlButton = form.querySelector("[data-youtube-cache-clear-url]");
        const submit = form.querySelector('button[type="submit"]');
        const status = youtubeCachePanel.querySelector("[data-youtube-cache-status]");
        const progress = youtubeCachePanel.querySelector("[data-youtube-cache-progress]");
        const track = progress.querySelector(".status-progress");
        const fill = track.querySelector(".status-progress-fill");
        const recent = youtubeCachePanel.querySelector("[data-youtube-cache-recent]");
        const fileList = recent.querySelector("ul");
        let recentFiles = [];
        let latestResult = null;
        let recentRequest = 0;
        let busy = false;

        function setStatus(message, state, percent = null) {
            status.dataset.state = state;
            setTextIfChanged(status, message);
            progress.hidden = percent === null;
            fill.style.width = percent === null ? "" : `${percent}%`;
            if (percent !== null) {
                track.setAttribute("aria-valuenow", String(percent));
                track.setAttribute("aria-valuetext", message);
            } else {
                track.removeAttribute("aria-valuenow");
                track.removeAttribute("aria-valuetext");
            }
        }

        function showDownloadProgress(snapshot, mode) {
            if (snapshot?.phase === "processing") {
                setStatus(`Processing YouTube ${mode}…`, "running");
                return;
            }
            const downloaded = snapshot?.downloaded_bytes;
            if (snapshot?.phase !== "downloading" || !Number.isSafeInteger(downloaded) || downloaded < 0) {
                setStatus(`Preparing YouTube ${mode}…`, "running");
                return;
            }
            const stream = ["audio", "video"].includes(snapshot.stream)
                ? `YouTube ${snapshot.stream} stream` : "YouTube media";
            const total = snapshot.total_bytes;
            const measured = Number.isSafeInteger(total) && total > 0 && downloaded <= total;
            const percent = measured ? Math.floor(progressPercentFromCounts(downloaded, total)) : null;
            const downloadedLabel = numberFormatter.format(downloaded);
            const transferred = measured
                ? `${downloadedLabel} / ${numberFormatter.format(total)} bytes (${percent}%)`
                : `${downloadedLabel} bytes received`;
            setStatus(`Downloading ${stream}… · ${transferred}`, "running", percent);
        }

        function syncUrlClearButton() {
            const available = !urlInput.disabled && Boolean(urlInput.value.trim());
            clearUrlButton.hidden = !available;
            clearUrlButton.classList.toggle("is-visible", available);
        }

        function setBusy(value) {
            busy = value;
            for (const control of form.elements) control.disabled = value;
            syncUrlClearButton();
        }

        function sameOriginUrl(value) {
            const parsed = typeof value === "string" && value ? new URL(value, window.location.href) : null;
            if (!parsed || parsed.origin !== window.location.origin) {
                throw new Error("The YouTube cache service returned an invalid link.");
            }
            return value;
        }

        async function requestJson(url, options = {}) {
            const response = await fetch(sameOriginUrl(url), {
                cache: "no-store",
                ...options,
                headers: { Accept: "application/json", ...options.headers },
            });
            const data = await response.json().catch(() => null);
            if (!response.ok || !data) {
                throw new Error(data?.error || "Could not reach the YouTube cache service.");
            }
            return data;
        }

        function renderRecentFiles(items) {
            const includeLatest = latestResult
                && !items.some((item) => item.download_url === latestResult.download_url);
            const files = includeLatest ? [latestResult, ...items] : items;
            const currentList = Array.from(fileList.querySelectorAll("a"));
            if (currentList.length === files.length && files.every((item, index) =>
                currentList[index].getAttribute("href") === item.download_url
                && currentList[index].title === item.filename)) return;

            const rows = files.map((item) => {
                const row = document.createElement("li");
                const link = document.createElement("a");
                const label = document.createElement("span");
                link.className = "secondary-button youtube-cache-file";
                link.href = sameOriginUrl(item.download_url);
                link.download = "";
                link.title = item.filename;
                label.textContent = item.filename;
                link.append(label);
                row.append(link);
                return row;
            });
            fileList.replaceChildren(...rows);
            recent.hidden = rows.length === 0;
        }

        async function refreshRecentFiles() {
            const request = ++recentRequest;
            try {
                const data = await requestJson(recent.dataset.youtubeCacheRecent);
                if (request !== recentRequest || !Array.isArray(data.items)) return;
                renderRecentFiles(data.items);
                recentFiles = data.items;
            } catch (_error) {
                // Keep the links already shown if the recent-cache request fails.
            }
        }

        async function waitForDownload(statusUrl, mode) {
            let result = await requestJson(statusUrl);
            while (result.status === "running") {
                showDownloadProgress(result.progress, mode);
                await new Promise((resolve) => window.setTimeout(resolve, 500));
                result = await requestJson(statusUrl);
            }
            if (result.status !== "completed" || !result.filename) {
                throw new Error(result.error || "The YouTube download could not be completed.");
            }
            return result;
        }

        function syncSubmitLabel() {
            submit.textContent = modeControl.value === "audio" ? "Cache audio" : "Cache video";
        }

        function restoreMode(mode) {
            modeControl.value = mode;
            window.CACHELIKES_SEGMENTED_CONTROLS?.sync(modeSegment);
            syncSubmitLabel();
        }

        form.addEventListener("change", (event) => {
            if (event.target.name !== "mode") return;
            syncSubmitLabel();
            if (page.hasAttribute("data-youtube-cache-selected")) {
                rememberYoutubeOutput(modeControl.value);
            }
        });

        urlInput.addEventListener("input", syncUrlClearButton);
        urlInput.addEventListener("focus", syncUrlClearButton);
        clearUrlButton.addEventListener("mousedown", (event) => event.preventDefault());
        clearUrlButton.addEventListener("click", () => {
            urlInput.value = "";
            urlInput.dispatchEvent(new Event("input", { bubbles: true }));
            urlInput.focus();
        });
        syncUrlClearButton();

        form.addEventListener("submit", async (event) => {
            event.preventDefault();
            if (busy) return;

            const mode = modeControl.value;
            const url = urlInput.value.trim();
            setBusy(true);
            setStatus(`Preparing YouTube ${mode}…`, "running");
            try {
                const job = await requestJson(form.action, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ url, mode }),
                });
                const result = await waitForDownload(job.status_url, mode);
                sameOriginUrl(result.download_url);
                latestResult = result;
                renderRecentFiles(recentFiles);
                void refreshRecentFiles();
                setStatus(
                    result.cached ? "Already cached." : "Cached successfully.",
                    "completed",
                    result.cached ? null : 100,
                );
            } catch (error) {
                setStatus(error.message, "error");
            } finally {
                setBusy(false);
            }
        });
        return { modeControl, urlInput, restoreMode, refreshRecentFiles };
    }

    function initializeCacheSourceSwitcher() {
        if (!cacheSourceSwitcher) return;
        const trigger = cacheSourceSwitcher.querySelector("[data-cache-source-switcher-trigger]");
        const menu = cacheSourceSwitcher.querySelector("[data-cache-source-switcher-menu]");
        const options = Array.from(cacheSourceSwitcher.querySelectorAll(cacheSourceMenuItemSelector));
        if (!trigger || !menu || !options.length) return;
        const youtubeForm = initializeYoutubeCacheForm();

        function restoreYoutubeSelection() {
            if (!youtubeForm) return;
            const mode = window.history.state?.cacheYoutubeOutput;
            if (currentCacheContentMode() === "media" && (mode === "video" || mode === "audio")) {
                setYoutubeCacheSelected(true);
                youtubeForm.restoreMode(mode);
                void youtubeForm.refreshRecentFiles();
            } else if (page.hasAttribute("data-youtube-cache-selected")) {
                setYoutubeCacheSelected(false);
            }
        }

        function navigableOptions() {
            return options.filter((option) => !option.hidden);
        }

        function selectedOption() {
            const availableOptions = navigableOptions();
            return availableOptions.find((option) => option.getAttribute("aria-selected") === "true")
                || availableOptions[0];
        }

        function setActiveOption(option) {
            options.forEach((candidate) => candidate.classList.toggle("is-active", candidate === option));
            if (option?.id) {
                trigger.setAttribute("aria-activedescendant", option.id);
                option.scrollIntoView({ block: "nearest" });
            }
        }

        function setMenuOpen(isOpen) {
            cacheSourceSwitcher.classList.toggle("is-cache-source-menu-open", isOpen);
            trigger.setAttribute("aria-expanded", String(isOpen));
            menu.hidden = !isOpen;
            if (isOpen) {
                setActiveOption(selectedOption());
            } else {
                trigger.removeAttribute("aria-activedescendant");
            }
        }

        function navigateToOption(option) {
            if (option.hidden) return;
            if (option.hasAttribute("data-youtube-cache-option")) {
                setMenuOpen(false);
                setYoutubeCacheSelected(true);
                const { modeControl, urlInput } = youtubeForm;
                rememberYoutubeOutput(modeControl.value);
                (urlInput.disabled ? trigger : urlInput).focus({ preventScroll: true });
                void youtubeForm.refreshRecentFiles();
                return;
            }
            if (option.dataset.cacheSourceSwitcherOption === sourceKey
                && page.hasAttribute("data-youtube-cache-selected")) {
                setMenuOpen(false);
                setYoutubeCacheSelected(false);
                rememberYoutubeOutput(null);
                trigger.focus({ preventScroll: true });
                return;
            }
            const targetPath = option.dataset.cacheSourceSwitcherPath || "";
            if (!targetPath) return;

            const targetUrl = new URL(targetPath, window.location.origin);
            const selectedPath = cacheSelectionPathPattern.exec(targetUrl.pathname);
            if (selectedPath) {
                const supportedModes = (option.dataset.cacheSourceContentModes || "text,media").split(",");
                const requestedMode = currentCacheContentMode();
                const selectedMode = supportedModes.includes(requestedMode) ? requestedMode : supportedModes[0];
                const selectedBrowser = currentCacheBrowser();
                const supportsSelectedBrowser = (option.dataset.cacheSourceBrowsers || "")
                    .split(",").includes(selectedBrowser);
                targetUrl.pathname = `/cache/${selectedPath[1]}/${selectedMode}/${supportsSelectedBrowser ? selectedBrowser : selectedPath[3]}`;
            }
            if (targetUrl.origin !== window.location.origin || targetUrl.href === window.location.href) {
                setMenuOpen(false);
                trigger.focus({ preventScroll: true });
                return;
            }
            window.location.assign(targetUrl.href);
        }

        trigger.addEventListener("click", () => {
            setMenuOpen(menu.hidden);
        });
        trigger.addEventListener("keydown", (event) => {
            if (event.key === "Escape") {
                if (menu.hidden) return;
                event.preventDefault();
                setMenuOpen(false);
                return;
            }
            if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
            event.preventDefault();
            setMenuOpen(true);
            const availableOptions = navigableOptions();
            if (!availableOptions.length) return;
            const selectedIndex = Math.max(availableOptions.indexOf(selectedOption()), 0);
            const targetIndex = event.key === "Home"
                ? 0
                : event.key === "End"
                    ? availableOptions.length - 1
                    : Math.min(
                        Math.max(selectedIndex + (event.key === "ArrowDown" ? 1 : -1), 0),
                        availableOptions.length - 1,
                    );
            setActiveOption(availableOptions[targetIndex]);
            availableOptions[targetIndex].focus({ preventScroll: true });
        });

        options.forEach((option) => {
            option.addEventListener("click", () => navigateToOption(option));
            option.addEventListener("keydown", (event) => {
                if (["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) {
                    event.preventDefault();
                    const availableOptions = navigableOptions();
                    const currentIndex = availableOptions.indexOf(option);
                    if (currentIndex < 0) return;
                    const nextIndex = event.key === "Home"
                        ? 0
                        : event.key === "End"
                            ? availableOptions.length - 1
                            : Math.min(
                                Math.max(currentIndex + (event.key === "ArrowDown" ? 1 : -1), 0),
                                availableOptions.length - 1,
                            );
                    setActiveOption(availableOptions[nextIndex]);
                    availableOptions[nextIndex].focus({ preventScroll: true });
                } else if (event.key === "Enter" || event.key === " ") {
                    event.preventDefault();
                    navigateToOption(option);
                } else if (event.key === "Escape") {
                    event.preventDefault();
                    setMenuOpen(false);
                    trigger.focus({ preventScroll: true });
                } else if (event.key === "Tab") {
                    setMenuOpen(false);
                }
            });
        });

        document.addEventListener("click", (event) => {
            if (!cacheSourceSwitcher.contains(event.target)) setMenuOpen(false);
        });
        document.addEventListener("keydown", (event) => {
            if (event.key === "Escape" && !menu.hidden) {
                setMenuOpen(false);
                trigger.focus({ preventScroll: true });
            }
        });
        restoreYoutubeSelection();
        window.addEventListener("popstate", restoreYoutubeSelection);
    }

    function resolveStatusFieldValue(element, data, fieldName) {
        const persistedValue = data[fieldName];
        const runningMaxField = runningMaximumFields[`${sourceKey}:${fieldName}`];
        if (!data.running || !runningMaxField) return persistedValue;

        const persistedNumber = Number(persistedValue);
        const runningNumber = Number(data[runningMaxField]);
        if (!Number.isFinite(runningNumber)) return persistedValue;
        if (!Number.isFinite(persistedNumber)) return runningNumber;
        return Math.max(persistedNumber, runningNumber);
    }

    function updateStatusFields(data) {
        statusFields.forEach((element) => {
            const fieldName = element.dataset.statusField;
            if (!fieldName) return;
            const rawValue = resolveStatusFieldValue(element, data, fieldName);
            if (element.dataset.statusFormat === "number") {
                setNumericDisplayIfChanged(element, formatMetricNumber(rawValue));
                return;
            }
            const fallback = element.dataset.statusFallback || "";
            if (element.dataset.statusFormat === "datetime") {
                setStatusValueIfChanged(
                    element,
                    rawValue === null || rawValue === undefined || rawValue === ""
                        ? fallback
                        : formatDatetime(rawValue),
                );
                return;
            }
            setStatusValueIfChanged(element, rawValue === null || rawValue === undefined || rawValue === ""
                ? fallback
                : String(rawValue));
        });
    }

    function renderProgressState(state) {
        if (!statusProgress || !statusProgressFill) return;
        const completePercent = clampPercent(state.completePercent);
        const auditPercent = clampPercent(state.auditPercent);
        const isIndeterminate = Boolean(state.isIndeterminate);
        statusProgress.classList.toggle("is-indeterminate", isIndeterminate);
        statusProgress.classList.toggle("is-unavailable", !isIndeterminate && state.hasMeasuredProgress === false);
        statusProgress.classList.toggle("is-auditing", auditPercent > 0 && !isIndeterminate);
        statusProgressFill.style.width = `${completePercent}%`;
        if (statusProgressAudit) statusProgressAudit.style.width = `${auditPercent}%`;
        if (state.detail) statusProgress.setAttribute("aria-valuetext", state.detail);
        if (isIndeterminate || state.hasMeasuredProgress === false) {
            statusProgress.removeAttribute("aria-valuenow");
        } else {
            statusProgress.setAttribute("aria-valuenow", String(Math.max(completePercent, auditPercent)));
        }
        if (state.label) setTextIfChanged(statusProgressValue, state.label);
        if (state.detail) setTextIfChanged(statusProgressDetail, state.detail);
    }

    function discoveryProgress(data) {
        const discovered = Number(data.discovered_tweets) || 0;
        const processed = (Number(data.downloaded_posts) || 0)
            + (Number(data.skipped_tweets) || 0)
            + (Number(data.failed_tweets) || 0);
        let completePercent = 0;
        let isIndeterminate = false;
        if (["collecting", "starting", "stopping"].includes(data.phase)) {
            isIndeterminate = true;
        } else if (
            ["downloading", "failed", "stopped"].includes(data.phase)
            || (successfulTerminalPhases.has(data.phase) && discovered > 0)
        ) {
            completePercent = progressPercentFromCounts(processed, Math.max(discovered, processed, 1));
        } else if (successfulTerminalPhases.has(data.phase)) {
            completePercent = 100;
        }
        return {
            completePercent,
            auditPercent: 0,
            isIndeterminate,
            hasMeasuredProgress: !isIndeterminate,
            label: `${clampPercent(completePercent)}%`,
            detail: "",
        };
    }

    function parseGrokAuditProgress(message) {
        const match = String(message || "").match(/Auditing Grok image quality\s+(\d+)\s*\/\s*(\d+)/i);
        if (!match) return null;
        const current = Number(match[1]);
        const total = Number(match[2]);
        if (!Number.isFinite(current) || !Number.isFinite(total) || total <= 0) return null;
        return { current, total, percent: progressPercentFromCounts(current, total) };
    }

    function grokAuditProgress(data) {
        const queued = Math.max(Number(data.queued_tweets) || 0, 0);
        const processed = Math.min(Math.max(Number(data.processed_tweets) || 0, 0), queued);
        const auditProgress = parseGrokAuditProgress(data.message);
        let completePercent = 0;
        let auditPercent = 0;
        let isIndeterminate = false;
        let detail = "No Grok sync is active.";

        if (auditProgress) {
            auditPercent = auditProgress.percent;
            detail = `Auditing image quality: ${formatMetricNumber(auditProgress.current)} of ${formatMetricNumber(auditProgress.total)} assets.`;
        } else if (data.running && !data.discovery_complete) {
            isIndeterminate = true;
            detail = queued > 0
                ? `Discovery is still running. ${formatMetricNumber(processed)} of ${formatMetricNumber(queued)} scheduled downloads processed; the total may increase.`
                : "Scanning the Grok library. The final download total is not known yet.";
        } else if (queued > 0) {
            completePercent = progressPercentFromCounts(processed, queued);
            const pending = Math.max(queued - processed, 0);
            detail = pending > 0
                ? `${formatMetricNumber(processed)} of ${formatMetricNumber(queued)} scheduled downloads processed; ${formatMetricNumber(pending)} pending.`
                : `${formatMetricNumber(processed)} of ${formatMetricNumber(queued)} scheduled downloads processed.`;
        } else if (successfulTerminalPhases.has(data.phase)) {
            completePercent = 100;
            detail = "No new Grok downloads were required for this run.";
        }

        return {
            completePercent,
            auditPercent,
            isIndeterminate,
            hasMeasuredProgress: !isIndeterminate,
            label: `${clampPercent(Math.max(completePercent, auditPercent))}%`,
            detail,
        };
    }

    function queueProgress(data) {
        const queued = Math.max(Number(data.queued_tweets) || 0, 0);
        const processed = Math.min(Math.max(Number(data.processed_tweets) || 0, 0), queued);
        const progressUnits = {
            answers: "answers",
            images: "image assets",
            conversations: "sessions",
            sessions: "sessions",
            resources: "resources",
        };
        const progressUnit = progressUnits[data.progress_unit] || "items";
        if (sourceKey === "copilot") {
            const metrics = data.performance_metrics && typeof data.performance_metrics === "object"
                ? data.performance_metrics
                : {};
            const expected = Math.max(Number(metrics.expected_sessions) || 0, 0);
            const cached = Math.max(Number(data.downloaded_posts) || 0, 0);
            if (data.discovery_complete !== true) {
                const workDetail = queued > 0
                    ? `${formatMetricNumber(processed)} of ${formatMetricNumber(queued)} discovered sessions processed.`
                    : `${formatMetricNumber(cached)} sessions cached.`;
                const totalDetail = expected > 0
                    ? `Copilot reports ${formatMetricNumber(expected)} total sessions; full history discovery is incomplete.`
                    : "The full history total is unknown.";
                return {
                    completePercent: 0,
                    auditPercent: 0,
                    isIndeterminate: Boolean(data.running),
                    hasMeasuredProgress: false,
                    label: data.running ? "Scanning" : "Partial",
                    detail: `${workDetail} ${totalDetail} Full-history completeness is unverified.`,
                };
            }
            const failed = Math.max(Number(data.failed_tweets) || 0, 0);
            const verifiedSuccess = data.phase === "finished"
                && metrics.sync_complete === true
                && failed === 0
                && processed >= queued;
            if (!verifiedSuccess && (!data.running || processed >= queued)) {
                return {
                    completePercent: 0,
                    auditPercent: 0,
                    isIndeterminate: Boolean(data.running),
                    hasMeasuredProgress: false,
                    label: data.running ? "Verifying" : "Partial",
                    detail: `${formatMetricNumber(processed)} / ${formatMetricNumber(queued)} sessions processed; ${formatMetricNumber(cached)} sessions cached; ${formatMetricNumber(failed)} session ${failed === 1 ? "failure" : "failures"}. Full-history completion is unverified.`,
                };
            }
        }
        const hasMeasuredProgress = queued > 0;
        const isIndeterminate = Boolean(data.running && !hasMeasuredProgress);
        const saving = data.running && data.phase === "committing";
        let completePercent = progressPercentFromCounts(processed, queued);
        if (saving || (sourceKey === "copilot" && data.running)) completePercent = Math.min(completePercent, 99);
        let label = "Ready";
        let detail = `No ${sourceLabel} sync is active.`;

        if (isIndeterminate) {
            label = "Scanning";
            detail = `Scanning ${sourceLabel}. The final work-item total is not known yet.`;
        } else if (data.phase === "failed" && hasMeasuredProgress) {
            const notProcessed = Math.max(queued - processed, 0);
            const percent = clampPercent(completePercent);
            label = `Failed at ${percent}%`;
            detail = `${formatMetricNumber(processed)} / ${formatMetricNumber(queued)} ${progressUnit} processed before failure (${percent}%); ${formatMetricNumber(notProcessed)} not processed.`;
        } else if (sourceKey === "zhihu" && successfulTerminalPhases.has(data.phase) && hasMeasuredProgress) {
            const metrics = data.performance_metrics && typeof data.performance_metrics === "object"
                ? data.performance_metrics
                : {};
            const reported = Math.max(Number(metrics.expected_answers ?? data.discovered_tweets) || 0, processed);
            const available = Math.max(Number(metrics.available_answers ?? queued) || 0, processed);
            const unavailable = Math.max(
                Number(metrics.unavailable_answers) || (reported - available),
                0,
            );
            const pending = available - processed;
            completePercent = progressPercentFromCounts(processed, available);
            label = `${clampPercent(completePercent)}%`;
            detail = `${formatMetricNumber(processed)} / ${formatMetricNumber(available)} available answers cached (${label}).`;
            if (pending > 0) detail += ` ${formatMetricNumber(pending)} pending.`;
            if (unavailable > 0) {
                detail += ` Zhihu reports ${formatMetricNumber(reported)} answers; ${formatMetricNumber(unavailable)} are unavailable in its answer list (for example, removed or restricted) and cannot be cached.`;
            }
        } else if (hasMeasuredProgress) {
            const pending = Math.max(queued - processed, 0);
            const percent = clampPercent(completePercent);
            label = `${percent}%`;
            detail = pending > 0
                ? `${formatMetricNumber(processed)} / ${formatMetricNumber(queued)} ${progressUnit} processed (${percent}%); ${formatMetricNumber(pending)} pending.`
                : `${formatMetricNumber(processed)} / ${formatMetricNumber(queued)} ${progressUnit} processed (${percent}%).`;
            if (saving && pending === 0) detail += " Saving cached items.";
        } else if (successfulTerminalPhases.has(data.phase)) {
            completePercent = 100;
            label = "100%";
            detail = `No new ${sourceLabel} resources were required for this run.`;
        } else if (data.phase === "stopped") {
            label = "Stopped";
            detail = `${sourceLabel} sync stopped before a work-item total was established.`;
        } else if (data.phase === "failed") {
            label = "Failed";
            detail = `${sourceLabel} sync failed before a work-item total was established.`;
        }

        return {
            completePercent,
            auditPercent: 0,
            isIndeterminate,
            hasMeasuredProgress: hasMeasuredProgress || successfulTerminalPhases.has(data.phase),
            label,
            detail,
        };
    }

    const progressStrategies = Object.freeze({
        discovery: discoveryProgress,
        "grok-audit": grokAuditProgress,
        queue: queueProgress,
    });

    function updateProgress(data) {
        if (data.running && data.phase === "queued") {
            // A queued task has not started, so it has no scan or work-item total to show.
            renderProgressState({
                completePercent: 0,
                auditPercent: 0,
                isIndeterminate: false,
                hasMeasuredProgress: false,
                label: "Queued",
                detail: "This task starts automatically. Stop removes it from the queue.",
            });
            return;
        }
        const strategy = sourceKey === "grok" && currentCacheContentMode() === "text"
            ? progressStrategies.queue
            : progressStrategies[progressStrategyName] || progressStrategies.queue;
        renderProgressState(strategy(data));
    }

    function updateProgressUnitLabel(data) {
        if (!progressProcessedLabel) return;
        const labels = {
            images: "Image assets processed",
            conversations: "Sessions processed",
            sessions: "Sessions processed",
            resources: "Resources processed",
        };
        setTextIfChanged(progressProcessedLabel, labels[data.progress_unit] || "Work items processed");
    }

    function updateActionState(data) {
        const browserDownloadReady = browserSessionPanel
            ? browserSessionPanel.dataset.browserDownloadReady !== "false"
            : true;
        const isRunning = Boolean(data.running);
        const shouldDisableStart = isRunning || !browserDownloadReady;
        const shouldDisableStop = !isRunning;
        if (startButton && startButton.disabled !== shouldDisableStart) startButton.disabled = shouldDisableStart;
        if (stopButton && stopButton.disabled !== shouldDisableStop) stopButton.disabled = shouldDisableStop;
        if (cacheActionRow) cacheActionRow.dataset.actionRunning = String(isRunning);
        if (startAction) startAction.hidden = isRunning;
        if (stopAction) stopAction.hidden = !isRunning;
    }

    function renderStatus(data) {
        const nextSignature = JSON.stringify(data);
        if (nextSignature === lastRenderedStatusSignature && !statusRefreshFailed) return;
        lastRenderedStatusSignature = nextSignature;
        statusRefreshFailed = false;
        updateStatusFields(data);
        setPhaseState(data.phase);
        updateProgressUnitLabel(data);
        updateProgress(data);
        updateActionState(data);
    }

    function scheduleStatusRefresh(delayMs = statusPollIntervalMs) {
        window.clearTimeout(statusPollTimer);
        if (!statusUrl || document.hidden) return;
        statusPollTimer = window.setTimeout(() => void refreshStatus(), delayMs);
    }

    async function refreshStatus() {
        if (!statusUrl || statusRefreshInFlight || document.hidden) return;
        statusRefreshInFlight = true;
        try {
            const requestUrl = new URL(statusUrl, window.location.href);
            const requestedMode = currentCacheContentMode();
            requestUrl.searchParams.set("content_mode", requestedMode);
            const response = await fetch(requestUrl, { cache: "no-store" });
            if (!response.ok) throw new Error(`Status request failed with ${response.status}`);
            const data = await response.json();
            if (requestedMode === currentCacheContentMode()) renderStatus(data);
        } catch (_error) {
            statusRefreshFailed = true;
            setTextIfChanged(statusProgressDetail, "Status refresh temporarily unavailable.");
        } finally {
            statusRefreshInFlight = false;
            scheduleStatusRefresh();
        }
    }

    function handleVisibilityChange() {
        window.clearTimeout(statusPollTimer);
        if (!document.hidden) void refreshStatus();
    }

    document.addEventListener("visibilitychange", handleVisibilityChange);
    window.addEventListener("pagehide", () => window.clearTimeout(statusPollTimer), { once: true });

    initializeCacheSourceSwitcher();
    initializeSectionTracking();
    void refreshStatus();
})();
