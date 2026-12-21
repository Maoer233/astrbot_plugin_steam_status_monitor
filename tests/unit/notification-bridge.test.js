"use strict";

// Exercise the exact script served to Chrome, without a browser or a live SDK.
const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const {bridgeSource, notificationScenario} = require("../integration/group-page.browser.js");
const {notifications} = require("../../pages/steam-monitor/group-draft.js");

function session() {
  const storage = new Map();
  const sessionStorage = {getItem: k => storage.get(k) ?? null, setItem: (k, v) => storage.set(k, v)};
  return function load() {
    const window = {};
    vm.runInNewContext(bridgeSource(notificationScenario), {window, sessionStorage, structuredClone});
    const sdk = window.AstrBotPluginPage;
    const endpoint = "groups/notifications";
    return {
      f: window.fixture,
      read: async (gid = "B") => notifications.view(await sdk.apiGet(endpoint, {group_id: gid}), gid),
      save: ({group_id, revision}, settings) => sdk.apiPost(endpoint, {group_id, revision, settings}),
    };
  };
}

test("notification bridge: failed and stale writes leave only the concurrent change on reload", async () => {
  const load = session();
  const {read, save, f} = load();
  const old = await read();
  const draft = notifications.edit(old.settings, "", "online", true);
  f.fail = true;
  assert.equal((await save(old, draft)).ok, false);
  assert.equal((await read()).revision, old.revision);
  assert.deepEqual((await load().read()).settings, {});
  f.fail = false;
  f.changePreferences();
  await assert.rejects(save(old, draft), {status: 409});
  const fresh = await load().read();
  assert.notEqual(fresh.revision, old.revision);
  assert.deepEqual(fresh.settings, {types: {rank: false}});
  assert.equal(f.posts.length, 2);
  assert.equal(f.unexpected.length, 0);
});

test("notification bridge: delayed save survives failed GET and reload only for its recipient", async () => {
  const load = session();
  const {read, save, f} = load();
  const base = await read();
  const [sid] = base.players;
  const group = notifications.edit(base.settings, "", "quiet", "22,8");
  const draft = notifications.edit(group, sid, "end", false);
  f.hold = true;
  const pending = save(base, draft);
  assert.deepEqual((await read()).settings, {});
  f.failRead = true;
  f.release();
  assert.equal((await pending).ok, true);
  await assert.rejects(read(), /private-fixture/);
  f.failRead = false;
  const saved = await read();
  assert.notEqual(saved.revision, base.revision);
  assert.deepEqual(saved.settings, draft);
  saved.settings.players[sid].types.end = true;
  assert.deepEqual((await read()).settings, draft);
  assert.equal(f.posts.length, 1);
  const next = load();
  assert.deepEqual((await next.read()).settings, draft);
  const other = await next.read("A");
  assert.ok(other.players.includes(sid));
  assert.deepEqual(other.settings, {});
  assert.equal(next.f.posts.length, 0);
  assert.equal(next.f.unexpected.length, 0);
});
