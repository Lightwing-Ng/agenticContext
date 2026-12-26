/* Code version: v1.6.3-codex.0 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const source = readFileSync(new URL("../app/web/static/wechat-browser-read.js", import.meta.url), "utf8");
const flush = () => new Promise(resolve => setImmediate(resolve));

function fixture(state, fetch, { preview = false, accountPreview = false, primaryPreview = false, accountRefreshing = false, accountSearch = false, conversation = false, historyState = null } = {}) {
    const statusUrl = "/api/browser/wechat/read/synthetic-task-identifier";
    let reloads = 0;
    const location = {
        href: "http://127.0.0.1:8666/browser?source=wechat",
        origin: "http://127.0.0.1:8666",
        reload() { reloads += 1; },
    };
    const title = { hidden: true };
    const copy = { textContent: "" };
    const retry = {
        hidden: true,
        disabled: false,
        addEventListener(_type, listener) { this.click = listener; },
    };
    const placeholder = { hidden: false, hasAttribute: () => false, removeAttribute() {} };
    const previewNodes = preview ? Array.from({ length: 2 }, () => ({
        hidden: false,
        hasAttribute: name => name === "data-wechat-read-preview",
        removeAttribute() {},
    })) : [];
    const elements = {
        "[data-wechat-read-title]": title,
        "[data-wechat-read-copy]": copy,
        "[data-wechat-read-retry]": retry,
    };
    const root = {
        dataset: {
            state, statusUrl, retryUrl: statusUrl, taskId: "synthetic-task", generation: "1",
            wechatReadAccountPreview: String(accountPreview),
            wechatReadPrimaryPreview: String(primaryPreview),
            wechatAccountSearch: String(accountSearch),
        },
        querySelector: selector => elements[selector],
        closest: selector => selector === ".browser-workspace"
            ? { querySelectorAll: () => [placeholder, ...previewNodes] } : conversation ? {} : null,
    };
    let now = 0;
    const waits = [];
    const deadlines = [];
    const windowListeners = new Map();
    const history = { state: historyState, replaceState(state) { this.state = state; } };
    vm.runInNewContext(source, {
        fetch,
        URL,
        AbortController,
        AbortSignal: {},
        Date: { now: () => now },
        window: {
            location,
            history,
            addEventListener(name, callback) { windowListeners.set(name, callback); },
            setTimeout(callback, delay) {
                const time = now + delay;
                const timer = {
                    delay,
                    canceled: false,
                    expire() {
                        assert.equal(timer.canceled, false);
                        now = Math.max(now, time);
                        callback();
                    },
                };
                if (delay === 10_000) deadlines.push(timer);
                else waits.push(timer.expire);
                return timer;
            },
            clearTimeout(timer) { timer.canceled = true; },
        },
        document: {
            querySelector: (selector) => selector === "[data-wechat-read-pending]"
                ? root : accountRefreshing ? {} : null,
            documentElement: { hasAttribute: () => false },
        },
    });
    return {
        root, retry, copy, placeholder, previewNodes, waits, deadlines, history,
        reloads: () => reloads,
        settleAccountRefresh() {
            accountRefreshing = false;
            windowListeners.get("wechat:account-refresh-settled")();
        },
    };
}

function stall(signal) {
    return new Promise((_resolve, reject) => {
        signal?.addEventListener("abort", () => reject(signal.reason), { once: true });
    });
}

test("stalled status bodies trigger bounded Retry without AbortSignal.timeout or a reload", async () => {
    const page = fixture("running", async (_url, { method, signal }) => {
        assert.equal(method, "GET");
        return { ok: true, json: () => stall(signal) };
    });
    for (let attempt = 0; attempt < 4; attempt++) {
        await flush();
        assert.equal(page.root.dataset.state, "running");
        assert.equal(page.deadlines[attempt]?.delay, 10_000);
        page.deadlines[attempt].expire();
        await flush();
        if (attempt < 3) page.waits.shift()();
    }
    assert.equal(page.root.dataset.state, "failed");
    assert.equal(page.placeholder.hidden, true);
    assert.equal(page.retry.hidden, false);
    assert.match(page.copy.textContent, /Lost contact with the local service/);
    assert.equal(page.reloads(), 0);
});

test("five immediate saved-view status errors still allow a healthy retry", async () => {
    let attempts = 0;
    const page = fixture("running", async () => {
        if (++attempts <= 5) return { ok: false, status: 503 };
        return {
            ok: true,
            json: async () => ({ task_id: "synthetic-task", generation: 1, state: "succeeded" }),
        };
    });
    for (let attempt = 0; attempt < 5; attempt++) {
        await flush();
        assert.equal(page.root.dataset.state, "running");
        assert.equal(page.retry.hidden, true);
        assert.equal(page.deadlines[attempt].canceled, true);
        page.waits.shift()();
    }
    await flush();
    assert.equal(attempts, 6);
    assert.equal(page.reloads(), 1);
});

test("a ready saved view waits for active account refresh to settle before reloading", async () => {
    const page = fixture("running", async () => ({
        ok: true,
        json: async () => ({ task_id: "synthetic-task", generation: 1, state: "succeeded" }),
    }), { accountRefreshing: true });
    await flush();
    assert.equal(page.reloads(), 0);
    page.settleAccountRefresh();
    assert.equal(page.reloads(), 1);
    page.settleAccountRefresh();
    assert.equal(page.reloads(), 1);
});

test("a stalled Retry request re-enables the button", async () => {
    const page = fixture("failed", (_url, { method, signal }) => {
        assert.equal(method, "POST");
        return stall(signal);
    });
    const retry = page.retry.click();
    assert.equal(page.retry.disabled, true);
    assert.equal(page.deadlines[0]?.delay, 10_000);
    page.deadlines[0].expire();
    await retry;
    assert.equal(page.retry.disabled, false);
    assert.match(page.copy.textContent, /The local service is unavailable/);
});

test("the polling limit keeps verified navigation visible and exposes Retry", async () => {
    const page = fixture("running", async () => ({
        ok: true,
        json: async () => ({ task_id: "synthetic-task", generation: 1, state: "running" }),
    }), { preview: true });
    for (let attempt = 0; attempt < 1_800; attempt++) {
        await flush();
        page.waits.shift()();
    }
    await flush();
    assert.equal(page.root.dataset.state, "failed");
    assert.equal(page.placeholder.hidden, true);
    assert.ok(page.previewNodes.every(node => !node.hidden));
    assert.equal(page.retry.hidden, false);
    assert.match(page.copy.textContent, /Showing the last verified conversations/);
});

test("an expired status keeps the verified preview and Retry only reloads the current view", async () => {
    const methods = [];
    const page = fixture("running", async (_url, { method }) => {
        methods.push(method);
        return { ok: false, status: 404 };
    }, { preview: true });
    await flush();
    assert.equal(page.root.dataset.state, "failed");
    assert.equal(page.placeholder.hidden, true);
    assert.ok(page.previewNodes.every(node => !node.hidden));
    assert.match(page.copy.textContent, /Showing the last verified conversations/);
    assert.equal(page.retry.hidden, false);
    assert.equal(page.reloads(), 0);
    assert.equal(page.waits.length, 0);

    await page.retry.click();
    assert.deepEqual(methods, ["GET"]);
    assert.equal(page.reloads(), 1);
});

test("a rejected saved view still hides the pending content", async () => {
    const page = fixture("running", async () => ({
        ok: true,
        json: async () => ({ task_id: "synthetic-task", generation: 1, state: "failed" }),
    }), { preview: true });
    await flush();
    assert.equal(page.root.dataset.state, "failed");
    assert.ok(page.previewNodes.every(node => node.hidden));
    assert.equal(page.retry.hidden, false);
});

for (const initialState of ["running", "failed"]) {
    test(`a failed account read keeps verified navigation from an initially ${initialState} document`, async () => {
        const page = fixture(initialState, async () => ({
            ok: true,
            json: async () => ({
                task_id: "synthetic-task", generation: 1, state: "failed",
                message: "Saved records could not be checked. Try loading this view again.",
            }),
        }), { preview: true, accountPreview: true });
        await flush();
        assert.equal(page.root.dataset.state, "failed");
        assert.equal(page.placeholder.hidden, true);
        assert.ok(page.previewNodes.every(node => !node.hidden));
        assert.match(page.copy.textContent, /Showing the last verified conversations/);
        assert.equal(page.retry.hidden, false);
        assert.equal(page.reloads(), 0);
    });
}

test("a failed account check keeps the primary archive identified and visible", async () => {
    const page = fixture("running", async () => ({
        ok: true,
        json: async () => ({ task_id: "synthetic-task", generation: 1, state: "failed" }),
    }), { preview: true, accountPreview: true, primaryPreview: true });
    await flush();
    assert.equal(page.root.dataset.state, "failed");
    assert.ok(page.previewNodes.every(node => !node.hidden));
    assert.match(page.copy.textContent, /Showing conversations from the primary archive/);
    assert.equal(page.retry.hidden, false);
});

test("a changed task identity still hides the earlier account navigation", async () => {
    const page = fixture("running", async () => ({
        ok: true,
        json: async () => ({ task_id: "different-task", generation: 1, state: "failed" }),
    }), { preview: true, accountPreview: true });
    await flush();
    assert.equal(page.root.dataset.state, "failed");
    assert.ok(page.previewNodes.every(node => node.hidden));
    assert.match(page.copy.textContent, /The saved-view task changed/);
});


async function checkLongRebuild(primaryPreview) {
    let reads = 0;
    const page = fixture("running", async () => ({
        ok: true,
        json: async () => ({
            task_id: "synthetic-task", generation: 1,
            state: ++reads > 1_800 ? "succeeded" : "running",
        }),
    }), { preview: true, accountPreview: true, primaryPreview });
    for (let attempt = 0; attempt < 1_800; attempt++) {
        await flush();
        assert.equal(page.root.dataset.state, "running");
        page.waits.shift()();
    }
    await flush();
    assert.ok(page.previewNodes.every(node => !node.hidden));
    assert.equal(page.reloads(), 1);
}

async function checkAccountReplacement(primaryPreview) {
    const next = "replacement-identifier-0123456789";
    const nextUrl = "/api/browser/wechat/read/" + next;
    const calls = [];
    const fetch = async (url, { method }) => {
        calls.push(method);
        const snapshot = method === "POST" ? {
            task_id: next, generation: 2, state: "running", status_url: nextUrl, retry_url: nextUrl,
        } : url.endsWith(next) ? {
            task_id: next, generation: 2, state: "succeeded",
        } : { task_id: "synthetic-task", generation: 1, state: "failed", reason: "source_generation_changed" };
        return { ok: true, json: async () => snapshot };
    };
    const options = { preview: true, accountPreview: true, primaryPreview };
    const page = fixture("running", fetch, { ...options, accountRefreshing: true });
    await flush();
    assert.deepEqual(calls, ["GET", "POST"]);
    assert.equal(page.root.dataset.taskId, next);
    assert.equal(page.root.dataset.state, "running");
    assert.ok(page.retry.hidden && page.previewNodes.every(n => !n.hidden));
    page.waits.shift()();
    await flush();
    assert.deepEqual(calls, ["GET", "POST", "GET"]);
    assert.equal(page.reloads(), 0);
    page.settleAccountRefresh();
    assert.equal(page.reloads(), 1);
    if (primaryPreview) {
        const again = fixture("running", fetch, { ...options, historyState: page.history.state });
        await flush();
        assert.deepEqual(calls, ["GET", "POST", "GET", "GET"]);
        assert.equal(again.reloads(), 0);
        assert.ok(!again.retry.hidden && again.previewNodes.every(node => !node.hidden));
    }
}

for (const primary of [false, true]) {
    const name = primary ? "primary" : "signed";
    test(`a ${name} account preview keeps polling a healthy long rebuild`, () => checkLongRebuild(primary));
    test(`a ${name} preview follows a replacement and defers reload until refresh settles`,
        () => checkAccountReplacement(primary));
}

test("an actual failure does not subscribe to another task", async () => {
    for (const primaryPreview of [false, true]) {
        const calls = [];
        const page = fixture("running", async (_url, { method }) => {
            calls.push(method);
            return { ok: true, json: async () => ({ task_id: "synthetic-task", generation: 1, state: "failed" }) };
        }, { preview: true, accountPreview: true, primaryPreview });
        await flush();
        assert.deepEqual(calls, ["GET"]);
        assert.equal(page.root.dataset.state, "failed");
        assert.ok(!page.retry.hidden && page.previewNodes.every(n => !n.hidden));
    }
});

test("a primary preview keeps Retry available when a replacement URL names the wrong task", async () => {
    const methods = [];
    const page = fixture("running", async (url, { method }) => {
        methods.push(method);
        return { ok: true, json: async () => method === "POST" ? {
            task_id: "different-identifier-0123456789", generation: 1, state: "running",
            status_url: url, retry_url: url,
        } : { task_id: "synthetic-task", generation: 1, state: "failed", reason: "source_generation_changed" } };
    }, { preview: true, accountPreview: true, primaryPreview: true });
    await flush();
    assert.deepEqual(methods, ["GET", "POST"]);
    assert.equal(page.root.dataset.state, "failed");
    assert.ok(!page.retry.hidden && page.previewNodes.every(node => !node.hidden));
    assert.equal(page.reloads(), 0);
    assert.equal(page.waits.length, 0);
});

test("an initially failed conversation checks its reason and cannot loop across reloads", async () => {
    const next = "replacement-conversation-0123456789";
    const statusUrl = "/api/browser/wechat/read/" + next;
    const calls = [];
    const fetch = async (url, { method }) => {
        calls.push(method);
        const value = method === "POST" ? {
            task_id: next, generation: 1, state: "running", status_url: statusUrl, retry_url: statusUrl,
        } : url.endsWith(next) ? {
            task_id: next, generation: 1, state: "succeeded",
        } : { task_id: "synthetic-task", generation: 1, state: "failed", reason: "source_generation_changed" };
        return { ok: true, json: async () => value };
    };
    const page = fixture("failed", fetch, { conversation: true });
    await flush();
    assert.deepEqual(calls, ["GET", "POST"]);
    page.waits.shift()();
    await flush();
    assert.equal(page.reloads(), 1);
    const again = fixture("running", fetch, { conversation: true, historyState: page.history.state });
    await flush();
    assert.deepEqual(calls, ["GET", "POST", "GET", "GET"]);
    assert.equal(again.reloads(), 0);
    assert.equal(again.retry.hidden, false);
});

test("an account keyword search can outlast its preview and follow one source change", async () => {
    const replacement = "replacement-search-task-0123456789";
    const statusUrl = "/api/browser/wechat/read/" + replacement;
    let reads = 0, subscriptions = 0;
    const page = fixture("running", async (url, { method }) => {
        if (method === "POST") {
            subscriptions++;
            return { ok: true, json: async () => ({
                task_id: replacement, generation: 1, state: "running", status_url: statusUrl, retry_url: statusUrl,
            }) };
        }
        const task_id = url.endsWith(replacement) ? replacement : "synthetic-task";
        const state = ++reads <= 1_800 ? "running" : "failed";
        return { ok: true, json: async () => ({ task_id, generation: 1, state, reason: "source_generation_changed" }) };
    }, { preview: true, accountPreview: true, primaryPreview: true, accountSearch: true });
    for (let attempt = 0; attempt < 1_801; attempt++) {
        await flush();
        assert.equal(page.root.dataset.state, "running");
        page.waits.shift()();
    }
    await flush();
    assert.equal(subscriptions, 1);
    assert.equal(page.root.dataset.state, "failed");
    assert.ok(!page.retry.hidden && page.previewNodes.every(node => !node.hidden));
});

test("an expired account search reloads once and still opens the completed replacement", async () => {
    const options = { accountSearch: true, preview: true, accountPreview: true, primaryPreview: true };
    const gone = async () => ({ ok: false, status: 404 });
    const first = fixture("running", gone, options);
    await flush();
    assert.equal(first.reloads(), 1);
    const afterRestart = { ...options, historyState: first.history.state };
    const stillGone = fixture("running", gone, afterRestart);
    await flush();
    assert.equal(stillGone.reloads(), 0);
    assert.ok(!stillGone.retry.hidden && stillGone.previewNodes.every(node => !node.hidden));
    const completed = fixture("running", async () => ({
        ok: true, json: async () => ({ task_id: "synthetic-task", generation: 1, state: "succeeded" }),
    }), afterRestart);
    await flush();
    assert.equal(completed.reloads(), 1);
});
