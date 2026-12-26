"use strict";

// Event-level checks with a tiny DOM stand-in; no browser, server or live bridge.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const root = path.resolve(__dirname, "../../pages/steam-monitor");
const read = name => fs.readFileSync(path.join(root, name), "utf8");
const x = "76561198000000001", y = "76561198000000002";
const group = id => ({id, name: "群" + id, platform: "bot", session: "bot:GroupMessage:0_" + id});
const groups = {
  A: [{sid: x, steam_name: "Alpha"}],
  B: [{sid: x, is_push_group: true}, {sid: y, steam_name: "Beta"}],
  C: [{sid: y, is_push_group: true}],
};

class Element {
  #disabled = false;
  get disabled() { return this.#disabled; }
  set disabled(value) { this.#disabled = Boolean(value); }

  constructor(tag) {
    this.tag = tag;
    this.dataset = {};
    this.style = {};
    this.children = [];
    this.value = "";
    this.textContent = "";
    this.className = "";
    this.options = [];
    this.isConnected = true;
    const classes = new Set();
    this.classList = {
      add: key => classes.add(key), remove: key => classes.delete(key), contains: key => classes.has(key),
    };
  }
  addEventListener(name, handler) { this["on" + name] = handler; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; this.textContent = ""; }
  setAttribute(key, value) { this[key] = value; }
  scrollIntoView() {}
  focus() {}
  get innerHTML() { return this.textContent; }
  set innerHTML(html) { this.textContent = html; }
}

async function page(extra = []) {
  const elements = new Map(), errors = [], posts = [];
  const dialogs = [], reads = [], listeners = new Map();
  const server = {groups, settings: {steam_group_mapping: []}, save: () => ({ok: true})};
  // The shared confirmation modal is outside #content and survives page renders.
  const dialog = new Map([...read("index.html").matchAll(/id="(page-dialog[^"]*)"/g)]
    .map(([, id]) => [id, new Element("div")]));
  dialog.get("page-dialog").classList = {
    add() { dialogs.push(dialog.get("page-dialog-title").textContent); },
    remove() {},
  };
  const content = new Element("main");
  Object.defineProperty(content, "innerHTML", {set(html) {
    for (const el of elements.values()) el.isConnected = false;
    elements.clear();
    for (const [, tag, id] of html.matchAll(/<(\w+)[^>]*\sid="([^"]+)"/g)) {
      assert.ok(!elements.has(id), "duplicate id: " + id);
      const el = new Element(tag);
      if (id.endsWith("-modal")) {
        el.querySelectorAll = () => [...elements].filter(([key, field]) =>
          key.startsWith(id.slice(0, -5)) && ["input", "textarea"].includes(field.tag)
        ).map(([, field]) => field);
      }
      elements.set(id, el);
    }
    // Use the rendered bounds rather than duplicating the schedule in the mock.
    for (const [tag] of html.matchAll(/<input\b[^>]*type="number"[^>]*>/g)) {
      const attr = name => tag.match(new RegExp(name + '="([^"]*)"'))?.[1];
      const field = elements.get(attr("id"));
      if (!field) continue;
      field.value = attr("value") ?? "";
      Object.defineProperty(field, "valueAsNumber", {
        get: () => field.value === "" ? NaN : Number(field.value),
      });
      field.checkValidity = () => field.valueAsNumber >= Number(attr("min") ?? -Infinity)
        && field.valueAsNumber <= Number(attr("max") ?? Infinity);
    }
  }});
  const get = id => id === "content" ? content : elements.get(id) || dialog.get(id);
  const bridge = {
    ready: () => new Promise(() => {}), // skip dashboard boot
    async apiGet(endpoint, params) {
      reads.push(endpoint);
      if (endpoint === "groups") {
        if (server.readError) throw new Error(server.readError);
        return {groups: server.groups, graph_revision:server.revision};
      }
      if (endpoint === "bindings") return {bindings: [{steamid: y, nickname: "备注乙"}]};
      if (endpoint === "push/settings") return {...server.push};
      if (endpoint === "settings" || endpoint === "settings/mapping") {
        if (server.settingsError) throw new Error(server.settingsError);
        return server.settings;
      }
      if (endpoint === "groups/names") return server.readDirectory ? server.readDirectory() : {
        joined_groups: server.directory || [..."ABCDE"].map(group).concat(extra), available_count: 1, platform_count: 1,
      };
      if (endpoint === "groups/health") return server.health();
      if (endpoint === "groups/notifications") return server.notifications(params.group_id);
      if (endpoint === "groups/backups") return server.backups();
      if (endpoint === "test/steam/keys") return server.report ? server.report() : keyReport({keys: []});
      if (endpoint === "poll/diagnostics") return server.poll ? server.poll() : pollReport();
      if (endpoint === "test/steam") return server.combined();
      if (endpoint.startsWith("players/avatar/")) return {};
      errors.push(endpoint);
      return {};
    },
    async apiPost(endpoint, payload) {
      posts.push({endpoint, payload: JSON.parse(JSON.stringify(payload))});
      return server.save();
    },
  };
  const context = vm.createContext({
    URLSearchParams, CSS: {escape: String}, AstrBotPluginPage: bridge, setTimeout, clearTimeout, performance,
    addEventListener(name, handler) {
      assert.ok(!listeners.has(name));
      listeners.set(name, handler);
    },
    document: {
      getElementById: get, createElement: tag => new Element(tag),
      querySelectorAll: () => [],
      querySelector: selector => selector === "#content .modal-overlay.show"
        ? [...elements.values()].find(el => el.classList.contains("show")) : null,
    },
  });
  context.window = context;
  const scripts = [...read("index.html").matchAll(/<script src="\.\/([^"]+)"/g)];
  for (const [, name] of scripts) vm.runInContext(read(name), context, {filename: name});
  context.toast = (msg, type) => { if (type === "error") errors.push(msg); };
  async function render() {
    await context.renderGroups();
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(errors, []);
  }
  await render();
  const rows = id => get(id).children;
  const player = sid => rows("monitor-players").find(row => row.dataset.sid === sid);
  const route = id => rows("route-list").find(row => row.children[0].children[0].value === group(id).session);
  const toggle = box => {
    assert.ok(!box.disabled, "disabled: " + box.value);
    box.checked = !box.checked;
    box.indeterminate = false;
    box.onchange();
  };
  const input = (id, value) => { get(id).value = value; get(id).oninput(); };
  const select = (id, value) => {
    assert.ok(!get(id).disabled);
    get(id).value = value;
    get(id).onchange();
  };
  const draft = () => JSON.parse(vm.runInContext("JSON.stringify(GroupDraft.details(groupDraft))", context));
  return {
    get, render, player, route, input, select, draft, toggle, posts, errors, server, reads, dialogs,
    ui: context,
    async openMapping() {
      const section = get("advanced-import");
      section.open = true;
      await section.ontoggle();
      return get("cfg-mapping");
    },
    unload() {
      const event = {preventDefault() { this.prevented = true; }};
      listeners.get("beforeunload")(event);
      return !!event.prevented;
    },
    fillNumbers() {
      for (const key of vm.runInContext("IK", context)) {
        if (get("cfg-" + key)) get("cfg-" + key).value = "1";
      }
    },
    decide: value => context.resolvePageDialog(value),
    async confirm(id = "draft-submit", answer = true) {
      const count = dialogs.length;
      const done = get(id).onclick();
      assert.equal(dialogs.length, count + 1);
      context.resolvePageDialog(answer);
      await done;
    },
    visible: () => rows("monitor-players").map(row => row.dataset.sid),
    check: sid => toggle(player(sid).children[0].children[0]),
    pick: id => toggle(rows("joined-groups").find(row => row.children[0].value === group(id).session).children[0]),
    box: id => route(id).children[0].children[0],
    refresh: () => context.refreshGroupNames(),
  };
}

function directoryReply(names) {
  return {
    group_names: names, available_count: 1, platform_count: 1,
    joined_groups: [..."ABCDE"].map(id => ({...group(id), name: names[id] || "群" + id})),
  };
}

async function notificationPage() {
  const p = await page();
  const view = {
    group_id: "B", revision: "private-revision", readonly: false, rank_subscribed: true,
    players: [x, y], settings: {},
    defaults: {notify_quiet_hours: "23,8", types: {
      start: true, end: true, online: false, offline: false, network: true,
      owned: false, achievement: true, rank: true,
    }},
  };
  p.server.notifications = gid => {
    assert.equal(gid, "B");
    return structuredClone(view);
  };
  p.load = async () => {
    p.input("notify-target", "B");
    await p.get("notify-load").onclick();
  };
  p.review = () => p.get("draft-items").children[0].textContent;
  p.view = view;
  assert.ok(!p.reads.includes("groups/notifications"));
  await p.load();
  assert.equal(p.get("notify-editor").hidden, false);
  return p;
}

test("notification draft: group and player inherit independently, review, undo and clear", async () => {
  const p = await notificationPage();
  assert.match(p.get("notify-effective").textContent, /23:00 至 次日 8:00/);
  assert.equal(p.get("notify-scope").children.length, 3);
  p.select("notify-kind-end", "off");
  p.select("notify-kind-rank", "off");
  p.select("notify-quiet", "window");
  p.select("notify-start-hour", "22");
  p.select("notify-scope", x);
  assert.ok(p.get("notify-row-rank").hidden);
  assert.match(p.get("notify-kind-end").children[0].textContent, /继承.*关闭/);
  assert.match(p.get("notify-effective").textContent, /22:00/);
  p.select("notify-kind-end", "on");
  p.select("notify-quiet", "off");
  assert.match(p.review(), /群默认.*静默.*22:00.*结束游戏.*关闭.*自动榜单/);
  assert.match(p.review(), /Alpha.*静默.*不静默.*结束游戏.*开启/);
  assert.ok(p.get("notify-load").disabled && p.get("monitored-panel").inert);
  assert.ok(p.unload());
  p.get("draft-undo").onclick();
  assert.equal(p.get("notify-quiet").value, "");
  assert.equal(p.get("notify-kind-end").value, "on");
  p.get("notify-reset").onclick();
  assert.doesNotMatch(p.review(), /Alpha/);
  p.select("notify-scope", "");
  assert.equal(p.get("notify-kind-rank").value, "off");
  await p.confirm("draft-clear", false);
  assert.ok(p.unload());
  await p.confirm("draft-clear");
  assert.equal(p.get("notify-kind-end").value, "");
  assert.ok(!p.unload() && !p.get("notify-target").disabled);
  assert.deepEqual(p.posts, []);
});

test("notification draft: preview matches one POST, then a fresh GET verifies the saved fields", async () => {
  const p = await notificationPage();
  p.select("notify-kind-owned", "on");
  p.select("notify-scope", y);
  p.select("notify-kind-owned", "off");
  p.select("notify-quiet", "off");
  const review = p.review();
  await p.render();
  assert.equal(p.review(), review);
  assert.equal(p.get("notify-scope").value, y);
  await p.confirm("draft-submit", false);
  assert.equal(p.posts.length, 0);
  assert.ok(p.dialogs[0].includes(review));
  assert.doesNotMatch(p.dialogs[0], /private-revision/);
  const prefs = {types: {owned: true}, players: {[y]: {types: {owned: false}, notify_quiet_hours: "0,0"}}};
  p.server.save = () => {
    p.view.settings = prefs;
    p.view.revision = "new";
    return {ok: true, changed: true};
  };
  const count = p.reads.length;
  const done = p.get("draft-submit").onclick();
  await p.get("draft-submit").onclick();
  p.decide(true);
  await done;
  assert.deepEqual(p.posts, [{endpoint: "groups/notifications",
    payload: {group_id: "B", revision: "private-revision", settings: prefs}}]);
  assert.deepEqual(p.reads.slice(count), ["groups/notifications"]);
  assert.match(p.get("draft-status").textContent, /已保存并回读/);
  assert.ok(!p.unload());
  p.get("notify-reset").onclick();
  assert.match(p.review(), /Beta.*关闭 → 继承/);
  p.select("notify-scope", "");
  p.get("notify-reset").onclick();
  p.server.save = () => { p.view.settings = {}; return {ok: true}; };
  await p.confirm();
  assert.deepEqual(p.posts[1].payload, {group_id: "B", revision: "new", settings: {}});
});

test("notification draft: locks competing relationship edits and preserves failed writes", async () => {
  const p = await notificationPage();
  p.check(x);
  p.toggle(p.box("E"));
  assert.ok(p.get("notify-editor").inert);
  p.select("notify-kind-start", "off");
  assert.equal(p.draft().length, 1);
  p.get("draft-undo").onclick();
  p.select("notify-kind-start", "off");
  const review = p.review();
  p.server.save = () => ({status: "error", message: "private-error"});
  await p.confirm();
  assert.equal(p.posts.length, 1);
  assert.equal(p.review(), review);
  assert.match(p.get("draft-status").textContent, /保存|保留草稿/);
  assert.doesNotMatch(p.get("draft-status").textContent, /private/);
  assert.ok(!p.get("draft-submit").disabled);
});

test("notification draft: conflict keeps the old preview and prevents stale resubmission", async () => {
  const p = await notificationPage();
  p.select("notify-kind-online", "on");
  const review = p.review();
  p.server.save = () => { throw Object.assign(new Error("private"), {status: 409}); };
  await p.confirm();
  assert.ok(p.get("draft-submit").disabled);
  assert.match(p.get("draft-read").textContent, /通知偏好/);
  p.view.revision = "changed";
  p.view.settings = {types: {online: false}};
  await p.get("draft-read").onclick();
  assert.equal(p.review(), review);
  assert.match(p.get("draft-status").textContent, /保留原草稿/);
  await p.get("draft-submit").onclick();
  assert.equal(p.posts.length, 1);
  p.get("draft-undo").onclick();
  assert.equal(p.get("notify-kind-online").value, "off");
  assert.ok(!p.get("notify-editor").inert && !p.unload());
});

test("notification draft: removing the recipient permits discarding a rejected, unreadable draft", async () => {
  const p = await notificationPage();
  p.select("notify-kind-rank", "off");
  p.server.save = () => ({status: "error", message: "接收范围已变化，请刷新后核对。"});
  await p.confirm();
  p.server.notifications = () => { throw new Error("missing group"); };
  await p.get("draft-read").onclick();
  assert.ok(p.get("draft-submit").disabled);
  await p.confirm("draft-clear");
  assert.ok(p.get("notify-editor").hidden && !p.get("notify-load").disabled);
  assert.ok(!p.unload());
  assert.equal(p.posts.length, 1);
});

for (const uncertain of [false, true]) {
  test("notification draft: failed readback never replays a " + (uncertain ? "lost" : "confirmed") + " POST", async () => {
    const p = await notificationPage();
    p.select("notify-kind-achievement", "off");
    const read = p.server.notifications;
    p.server.notifications = () => { throw new Error("private"); };
    p.server.save = () => {
      if (uncertain) throw new Error("private");
      return {ok: true};
    };
    await p.confirm();
    assert.ok(p.get("draft-submit").disabled && !p.get("draft-read").hidden);
    assert.doesNotMatch(p.get("draft-status").textContent, /private/);
    await p.render();
    await p.get("draft-read").onclick();
    assert.match(p.get("draft-status").textContent, /回读失败/);
    p.view.settings = {types: {achievement: false}};
    p.server.notifications = read;
    await p.get("draft-read").onclick();
    assert.equal(p.get("notify-kind-achievement").value, "off");
    assert.equal(p.posts.length, 1);
    assert.ok(!p.unload() && p.get("draft-submit").disabled);
  });
}

test("notification draft: readonly, malformed or detached reads never create an editable empty view", async () => {
  const p = await notificationPage();
  p.view.readonly = true;
  await p.load();
  assert.ok(p.get("notify-editor").inert);
  p.select("notify-kind-end", "off");
  assert.ok(!p.unload());
  p.view.readonly = false;
  p.view.settings = {players: {[x]: {types: {rank: true}}}};
  await p.load();
  assert.ok(p.get("notify-editor").hidden);
  p.view.settings = {};
  p.view.group_id = "C";
  await p.load();
  assert.ok(p.get("notify-editor").hidden);
  let release;
  p.server.notifications = () => new Promise(resolve => { release = resolve; });
  const done = p.load();
  assert.ok(p.get("notify-load").disabled);
  await p.render();
  release({...p.view, group_id: "B"});
  await done;
  assert.ok(p.get("notify-editor").hidden);
  assert.deepEqual(p.posts, []);
});

test("delayed directory patches labels and candidates without rebuilding players or refetching avatars", async () => {
  const p = await page();
  let release;
  p.server.readDirectory = () => new Promise(resolve => { release = resolve; });
  const start = p.reads.length;
  await p.render();
  assert.deepEqual(p.visible(), [x, y]);
  assert.match(p.get("group-detail-header").innerHTML, /群A/);
  const firstGroup = p.get("group-list").children[0];
  const detail = p.get("group-detail-body").innerHTML;
  assert.match(detail, /stageGroupRemoval/);
  p.check(x);
  const player = p.player(x);
  assert.equal(p.route("D"), undefined);
  release(directoryReply({A: "主群甲", B: "分发乙"}));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(p.player(x), player);
  assert.equal(p.get("group-list").children[0], firstGroup);
  assert.match(firstGroup.children[0].innerHTML, /主群甲/);
  assert.match(p.get("group-detail-header").innerHTML, /主群甲.*ID: A/);
  assert.equal(p.get("group-detail-body").innerHTML, detail);
  assert.match(player.children[0].children[1].children[1].textContent, /主群甲/);
  assert.match(player.children[0].children[1].children[2].textContent, /分发乙/);
  assert.equal(player.children[0].children[0].checked, true);
  assert.ok(p.route("D"));
  assert.deepEqual(p.reads.slice(start).sort(), ["bindings", "groups", "groups/names", "players/avatar/" + x]);
  assert.deepEqual(p.posts, []);
  assert.deepEqual(p.errors, []);
});

test("directory failure keeps local details; manual refresh preserves draft and only updates the current group", async () => {
  const p = await page();
  const start = p.reads.length;
  p.server.readDirectory = async () => { throw new Error("offline"); };
  await p.render();
  assert.match(p.get("joined-status").textContent, /群列表加载失败/);
  assert.deepEqual(p.visible(), [x, y]);
  assert.match(p.get("group-detail-body").innerHTML, /stageGroupRemoval/);
  p.check(x);
  p.ui.stageGroupRemoval("B", x);
  const before = p.draft();
  assert.deepEqual(before[0].removed, ["B"]);
  let release;
  p.server.readDirectory = () => new Promise(resolve => { release = resolve; });
  const refresh = p.refresh();
  const [a, b] = p.get("group-list").children;
  b.onclick();
  assert.ok(!a.classList.contains("active") && b.classList.contains("active"));
  const detail = p.get("group-detail-body").innerHTML;
  release(directoryReply({A: "甲", B: "乙"}));
  await refresh;
  assert.match(p.get("group-detail-header").innerHTML, /乙.*ID: B/);
  assert.match(p.get("joined-status").textContent, /匹配 5 \/ 5/);
  assert.deepEqual(p.draft(), before);
  assert.match(p.get("draft-items").children[0].children[0].textContent, /乙/);
  p.server.readDirectory = async () => { throw new Error("offline"); };
  await p.refresh();
  assert.match(p.errors.pop(), /刷新失败/);
  assert.match(p.get("group-detail-header").innerHTML, /乙.*ID: B/);
  assert.equal(p.get("group-detail-body").innerHTML, detail);
  assert.equal(p.player(x).children[0].children[0].checked, true);
  assert.deepEqual(p.draft(), before);
  const reads = p.reads.slice(start);
  assert.equal(reads.filter(key => key === "groups/names").length, 3);
  assert.deepEqual(reads.filter(key => key.startsWith("players/avatar/")),
    ["players/avatar/" + x, "players/avatar/" + x, "players/avatar/" + y]);
  assert.deepEqual(p.posts, []);
  assert.deepEqual(p.errors, []);
});

test("G1: cross-search group and player selections, distinct coverage before role filtering", async () => {
  const p = await page();
  p.input("group-search", "A");
  p.pick("A");
  p.input("group-search", "B");
  p.pick("B");
  assert.equal(p.get("selected-groups").children.length, 2);
  p.select("monitor-coverage", "common");
  p.select("monitor-role", "primary");
  assert.deepEqual(p.visible(), [x]);
  p.select("monitor-role", "push");
  assert.deepEqual(p.visible(), [x]);
  p.select("monitor-coverage", "partial");
  assert.deepEqual(p.visible(), []);
  p.select("monitor-role", "primary");
  assert.deepEqual(p.visible(), [y]);
  p.select("monitor-coverage", "any");
  p.input("monitor-search", "alpha");
  p.check(x);
  p.input("monitor-search", "备注乙");
  assert.deepEqual(p.visible(), [y]);
  p.get("check-players").onclick();
  assert.match(p.get("player-count").textContent, /已选 2.*隐藏 1/);
  assert.equal(p.draft().length, 0);
  assert.deepEqual(p.errors, []);
});

test("group search reuses matching rows without rebuilding the selection, editor or draft", async () => {
  const p = await page();
  p.pick("B");
  p.get("check-players").onclick();
  p.toggle(p.box("D"));
  p.input("monitor-search", "alpha");
  assert.match(p.get("player-count").textContent, /已选 2.*隐藏 1/);
  assert.equal(p.box("C").indeterminate, true);
  const draft = p.draft();
  assert.equal(draft.length, 2);
  const reads = p.reads.slice();
  const lists = ["selected-groups", "monitor-players", "route-list", "draft-items"];
  const before = lists.map(id => p.get(id).children.slice());
  const picker = p.get("joined-groups");
  const d = picker.children.find(row => row.children[0].value === group("D").session);
  p.input("group-search", " 群d ");
  assert.equal(picker.children.length, 1);
  assert.equal(picker.children[0], d);
  assert.match(p.get("joined-status").textContent, /已选 1 个群 · 匹配 1 \/ 5/);
  p.input("group-search", "missing");
  assert.equal(picker.children.length, 0);
  assert.match(p.get("joined-status").textContent, /匹配 0 \/ 5/);
  p.input("group-search", "B");
  assert.equal(picker.children[0].children[0].checked, true);
  lists.forEach((id, i) => {
    const current = p.get(id).children;
    assert.equal(current.length, before[i].length, id);
    current.forEach((node, j) => assert.equal(node, before[i][j], id));
  });
  assert.equal(p.box("C").indeterminate, true);
  assert.deepEqual(p.draft(), draft);
  assert.deepEqual(p.reads, reads);
  assert.deepEqual(p.posts, []);
  assert.deepEqual(p.errors, []);
});

test("group search bulk selection follows the latest query and refreshes same-ID platform locks", async () => {
  const other = {...group("D"), platform: "other", session: "other:GroupMessage:0_D"};
  const p = await page([other]);
  const picker = p.get("joined-groups");
  const chips = p.get("selected-groups");
  const selectMatches = () => p.get("select-matches").onclick();
  p.input("group-search", "A");
  selectMatches();
  assert.deepEqual(p.visible(), [x]);
  p.input("group-search", "C");
  selectMatches();
  assert.equal(chips.children.length, 2);
  assert.deepEqual(p.visible(), [x, y]);
  p.input("group-search", "D");
  selectMatches();
  assert.equal(chips.children.length, 2);
  assert.equal(picker.children.length, 2);
  const otherBox = () => picker.children.find(row => row.children[0].value === other.session).children[0];
  p.pick("D");
  assert.equal(otherBox().disabled, true);
  p.input("group-search", "");
  assert.equal(otherBox().disabled, true);
  chips.children[2].onclick();
  assert.ok(!otherBox().disabled);
  p.server.directory = [group("A"), {...other, name: "Renamed"}];
  await p.refresh();
  assert.equal(chips.children.length, 1);
  assert.deepEqual(p.visible(), [x]);
  p.input("group-search", "renamed");
  assert.equal(picker.children.length, 1);
  assert.equal(otherBox().checked, false);
  assert.deepEqual(p.posts, []);
  assert.deepEqual(p.errors, []);
});

test("checking and switching individual edits update controls without replacing the player list", async () => {
  const p = await page();
  const list = p.get("monitor-players"), rows = list.children;
  const alpha = p.player(x), beta = p.player(y);
  const editA = alpha.children[1], editB = beta.children[1];
  const reads = p.reads.slice();
  list.scrollTop = 87;
  p.check(x);
  assert.equal(p.box("C").checked, false);
  editB.onclick();
  assert.equal(editB["aria-pressed"], "true");
  assert.equal(p.box("C").checked, true);
  editA.onclick();
  assert.equal(editB.textContent, "单独编辑");
  assert.equal(editA.textContent, "编辑中");
  p.get("edit-selection").onclick();
  assert.equal(editA["aria-pressed"], "false");
  assert.match(p.get("edit-scope").textContent, /已勾选玩家.*1 人/);
  editA.onclick();
  p.check(y);
  assert.equal(editA.textContent, "单独编辑");
  assert.equal(p.get("edit-selection").hidden, true);
  assert.equal(p.box("C").indeterminate, true);
  p.check(x);
  assert.equal(p.box("C").checked, true);
  assert.equal(p.box("C").indeterminate, false);
  p.get("clear-players").onclick();
  assert.equal(p.get("route-panel").hidden, true);
  assert.equal(beta.children[0].children[0].checked, false);
  assert.equal(list.children, rows);
  assert.equal(p.player(x), alpha);
  assert.equal(p.player(y), beta);
  assert.equal(list.scrollTop, 87);
  assert.deepEqual(p.reads, reads);
  assert.deepEqual(p.posts, []);
  assert.deepEqual(p.errors, []);
});

test("selecting matches keeps hidden checks; clearing resets both without redrawing the draft", async () => {
  const p = await page();
  p.check(x);
  p.toggle(p.box("D"));
  const before = p.draft(), reads = p.reads.slice();
  p.player(x).children[1].onclick();
  p.input("monitor-search", "Beta");
  const beta = p.player(y), box = beta.children[0].children[0];
  const review = p.get("draft-items").children[0];
  p.get("check-players").onclick();
  assert.equal(box.checked, true);
  assert.equal(p.get("edit-selection").hidden, true);
  assert.match(p.get("player-count").textContent, /匹配 1 \/ 2.*已选 2.*隐藏 1/);
  assert.equal(p.box("D").indeterminate, true);
  beta.children[1].onclick();
  assert.equal(p.box("D").checked, false);
  p.get("clear-players").onclick();
  assert.equal(p.player(y), beta);
  assert.equal(box.checked, false);
  assert.equal(beta.children[1]["aria-pressed"], "false");
  assert.match(p.get("player-count").textContent, /已选 0$/);
  assert.match(p.get("edit-scope").textContent, /待增删玩家.*1 人/);
  assert.equal(p.box("D").checked, true);
  assert.equal(p.box("D").disabled, true);
  assert.equal(p.get("draft-items").children[0], review);
  p.get("check-players").onclick();
  assert.match(p.get("player-count").textContent, /已选 1$/);
  assert.equal(p.box("D").disabled, false);
  p.input("monitor-search", "");
  assert.equal(p.player(x).children[0].children[0].checked, false);
  assert.equal(p.player(x).children[1]["aria-pressed"], "false");
  assert.equal(p.player(y), beta);
  assert.deepEqual(p.draft(), before);
  p.toggle(p.box("D"));
  assert.deepEqual(p.draft().map(item => item.sid).sort(), [x, y]);
  assert.deepEqual(p.reads, reads);
  assert.deepEqual(p.posts, []);
  assert.deepEqual(p.errors, []);
});

test("player search reuses candidates and keeps hidden checked players in mixed route actions", async () => {
  const p = await page();
  p.check(x);
  p.toggle(p.box("D"));
  p.input("monitor-search", "备注乙");
  p.check(y);
  p.input("route-search", "群C");
  const beta = p.player(y), candidate = p.route("C"), box = p.box("C");
  const before = p.draft(), reads = p.reads.slice();
  assert.equal(box.indeterminate, true);
  p.input("monitor-search", "  BETA ");
  assert.equal(p.player(y), beta);
  assert.match(p.get("draft-count").textContent, /筛选外 1 位/);
  p.input("monitor-search", "missing");
  assert.deepEqual(p.visible(), []);
  assert.match(p.get("player-count").textContent, /匹配 0 \/ 2.*已选 2.*隐藏 2/);
  assert.equal(p.route("C"), candidate);
  p.input("monitor-search", x);
  assert.deepEqual(p.visible(), [x]);
  assert.equal(p.player(x).children[0].children[0].checked, true);
  assert.doesNotMatch(p.get("draft-count").textContent, /筛选外/);
  p.input("monitor-search", "备注乙");
  assert.match(p.get("draft-items").children[0].children[0].textContent, /筛选外.*Alpha/);
  assert.equal(p.get("route-search").value, "群C");
  assert.equal(p.box("C"), box);
  assert.equal(box.indeterminate, true);
  assert.deepEqual(p.draft(), before);
  p.toggle(box);
  assert.deepEqual(p.draft().map(item => item.sid), [x]);
  assert.ok(p.draft()[0].added.some(g => g.id === "C"));
  assert.equal(p.box("C").checked, true);
  p.get("draft-undo").onclick();
  assert.deepEqual(p.draft(), before);
  assert.equal(p.box("C").indeterminate, true);
  assert.deepEqual(p.reads, reads);
  assert.deepEqual(p.posts, []);
  assert.deepEqual(p.errors, []);
});

test("player search keeps individual edits pinned until the user returns to the checked scope", async () => {
  const p = await page();
  p.check(y);
  p.player(x).children[1].onclick();
  p.input("route-search", "D");
  const box = p.box("D");
  p.input("monitor-search", "Beta");
  assert.deepEqual(p.visible(), [y]);
  assert.match(p.get("edit-scope").textContent, /单独编辑.*Alpha/);
  assert.equal(p.box("D"), box);
  p.toggle(box);
  assert.deepEqual(p.draft().map(item => item.sid), [x]);
  p.input("monitor-search", "");
  assert.equal(p.player(x).children[1]["aria-pressed"], "true");
  assert.equal(p.box("D").checked, true);
  p.get("edit-selection").onclick();
  assert.equal(p.player(x).children[1]["aria-pressed"], "false");
  assert.equal(p.get("route-search").value, "");
  assert.equal(p.box("D").checked, false);
  p.input("monitor-search", "Alpha");
  p.check(x);
  assert.equal(p.box("D").indeterminate, true);
  assert.deepEqual(p.posts, []);
  assert.deepEqual(p.errors, []);
});

test("G2: mixed checkbox fills only missing routes and restores the original half state", async () => {
  const p = await page();
  p.get("check-players").onclick();
  assert.equal(p.box("B").checked, true);
  assert.equal(p.box("B").indeterminate, false);
  assert.equal(p.box("C").indeterminate, true);
  p.toggle(p.box("C"));
  assert.deepEqual(p.draft().map(row => row.sid), [x]);
  assert.equal(p.box("C").checked, true);
  p.toggle(p.box("C"));
  assert.deepEqual(p.draft().map(row => [row.sid, row.removed]), [[y, ["C"]]]);
  p.route("C").children.find(button => button.textContent === "恢复").onclick();
  assert.equal(p.box("C").indeterminate, true);
  assert.deepEqual(p.draft(), []);
  assert.deepEqual(p.posts, []);
});

test("G3: shared group controls allow per-player overrides without losing manual edits", async () => {
  const p = await page();
  p.player(x).children[1].onclick();
  p.toggle(p.box("D"));
  p.get("check-players").onclick();
  const promote = id => p.route(id).children.find(button => button.textContent === "设为主群").onclick();
  promote("D");
  p.player(x).children[1].onclick();
  promote("E");
  p.player(y).children[1].onclick();
  p.toggle(p.get("keep-old"));
  promote("C");
  assert.deepEqual(p.draft().map(r => [r.sid, r.preferred, r.added.map(g => g.id), r.keepOld]),
    [[x, "E", ["D", "E"], true], [y, "C", [], false]]);
  assert.deepEqual(p.errors, []);
  assert.deepEqual(p.posts, []);
});

test("G4: hidden drafts survive scope changes, directory refresh and full page recreation", async () => {
  const p = await page();
  p.check(x);
  p.toggle(p.box("D"));
  p.input("route-search", "E");
  p.toggle(p.box("E"));
  p.input("monitor-search", "Beta");
  p.check(y);
  p.get("clear-players").onclick();
  const before = p.draft();
  assert.deepEqual(before[0].added.map(g => g.id), ["D", "E"]);
  p.pick("A");
  p.pick("B");
  p.select("monitor-coverage", "partial");
  p.select("monitor-role", "primary");
  await p.refresh();
  assert.deepEqual(p.draft(), before);
  await p.render();
  assert.deepEqual(p.draft(), before);
  assert.match(p.get("draft-count").textContent, /^1 /);
  p.check(x);
  assert.ok(p.box("D").checked && p.box("E").checked);
  p.get("draft-undo").onclick();
  assert.deepEqual(p.draft()[0].added.map(g => g.id), ["D"]);
  assert.deepEqual(p.posts, []);
});

test("scoped removal only stages matching roles; fill selected groups skips existing pairs", async () => {
  const p = await page();
  p.pick("A");
  p.pick("B");
  p.select("monitor-role", "push");
  p.get("check-players").onclick();
  p.get("remove-players").onclick();
  p.select("monitor-role", "all");
  p.get("check-players").onclick();
  p.get("fill-missing").onclick();
  assert.deepEqual(p.draft().map(r => [r.sid, r.removed, r.added.map(g => g.id)]),
    [[x, ["B"], []], [y, [], ["A"]]]);
  assert.deepEqual(p.errors, []);
  assert.deepEqual(p.posts, []);
});

test("all-player candidates use sparse lookups and expand only the clicked fill scope", async () => {
  const p = await page();
  const size = 100;
  const ids = Array.from({length: size}, (_, i) => String(10000 + i));
  const sids = ids.map((_, i) => String(BigInt(x) + BigInt(i)));
  p.server.directory = ids.map(group);
  p.server.groups = Object.fromEntries(ids.map((id, i) => [id, [
    {sid: sids[i], steam_name: "Player " + i},
    {sid: sids[(i + 1) % size], is_push_group: true},
  ]]));
  // Count index reads rather than comparing machine-dependent Node timings.
  const build = p.ui.monitorPlayerIndex;
  let lookups = 0;
  p.ui.monitorPlayerIndex = data => {
    const players = build(data);
    const get = players.get.bind(players);
    players.get = sid => { lookups++; return get(sid); };
    return players;
  };
  await p.render();
  const reads = p.reads.slice();
  const rows = p.get("monitor-players").children.slice();
  lookups = 0;
  p.get("check-players").onclick();
  assert.ok(lookups > 0 && lookups <= size * 5, "player lookups: " + lookups);
  assert.equal(rows.length, size);
  rows.forEach((row, i) => {
    assert.equal(p.get("monitor-players").children[i], row);
    assert.equal(row.children[0].children[0].checked, true);
  });
  assert.equal(p.get("route-list").children.length, size);
  assert.equal(p.box(ids[0]).indeterminate, true);
  assert.match(p.route(ids[0]).children[0].children[1].children[1].textContent, /分发 1\/99.*主群保护 1 人/);
  assert.deepEqual(p.draft(), []);
  p.input("route-search", ids[0]);
  p.get("fill-matches").onclick();
  const draft = p.draft();
  assert.deepEqual(new Set(draft.map(item => item.sid)), new Set(sids.slice(2)));
  assert.ok(draft.every(item => item.added.length === 1 && item.added[0].id === ids[0]));
  assert.equal(p.get("fill-matches").disabled, true);
  assert.equal(p.box(ids[0]).checked, true);
  p.get("draft-undo").onclick();
  assert.deepEqual(p.draft(), []);
  assert.equal(p.box(ids[0]).indeterminate, true);
  assert.deepEqual(p.reads, reads);
  assert.deepEqual(p.posts, []);
  assert.deepEqual(p.errors, []);
});

test("candidate counts protect both primary roles and respect per-player removals during fill", async () => {
  const p = await page();
  for (const id of ["A", "B", "C"]) p.pick(id);
  p.get("check-players").onclick();
  const fill = p.get("fill-missing");
  assert.equal(fill.textContent, "补齐所选群 (2)");
  p.player(x).children[1].onclick();
  p.route("C").children.find(el => el.textContent === "设为主群").onclick();
  p.get("edit-selection").onclick();
  assert.equal(p.box("C").checked, true);
  assert.equal(fill.textContent, "补齐所选群 (1)");
  p.toggle(p.box("C"));
  assert.equal(fill.textContent, "补齐所选群 (1)");
  fill.onclick();
  assert.equal(fill.disabled, true);
  const [first, second] = p.draft();
  assert.equal(first.preferred, "C");
  assert.equal(first.autoAdded, "C");
  assert.deepEqual(first.removed, []);
  assert.deepEqual(second.removed, ["C"]);
  assert.deepEqual(second.added.map(g => g.id), ["A"]);
  p.route("C").children.find(el => el.textContent === "恢复").onclick();
  assert.deepEqual(p.draft()[0], first);
  assert.deepEqual(p.draft()[1].removed, []);
  assert.equal(p.box("C").checked, true);
  assert.deepEqual(p.posts, []);
  assert.deepEqual(p.errors, []);
});

test("same-number groups need an explicit platform; matching fill cannot choose one silently", async () => {
  const other = {...group("D"), platform: "other", session: "other:GroupMessage:0_D"};
  const p = await page([other]);
  p.check(x);
  p.input("route-search", "D");
  assert.equal(p.get("fill-matches").disabled, true);
  const otherBox = () => p.get("route-list").children[1].children[0].children[0];
  p.toggle(otherBox());
  assert.equal(otherBox().checked, true);
  assert.equal(p.box("D").disabled, true);
  assert.equal(p.box("D").checked, false);
  assert.equal(p.draft()[0].added[0].session, other.session);
  assert.deepEqual(p.errors, []);
  assert.deepEqual(p.posts, []);
});

test("no checked players: bulk switch only targets pending pairs; scope is not implicitly widened", async () => {
  const p = await page();
  p.check(x);
  p.toggle(p.box("D"));
  p.get("clear-players").onclick();
  assert.equal(p.get("remove-players").hidden, true);
  assert.equal(p.box("E").disabled, true);
  p.route("E").children.find(el => el.textContent === "设为主群").onclick();
  assert.deepEqual(p.draft().map(row => [row.sid, row.preferred]), [[x, "E"]]);
  p.get("automatic").onclick();
  assert.deepEqual(p.draft().map(row => row.added.map(g => g.id)), [["D"]]);
  assert.deepEqual(p.errors, []);
  assert.deepEqual(p.posts, []);
});

function editMixed(p) {
  p.check(x);
  p.toggle(p.box("D"));
  p.toggle(p.box("B"));
  p.route("D").children.find(button => button.textContent === "设为主群").onclick();
  p.input("monitor-search", "Beta");
  p.player(y).children[1].onclick();
  p.toggle(p.box("E"));
}

// Capture the visible review before opening the dialog: both actions redraw the panel.
async function cancelReview(p) {
  const before = p.draft();
  const rows = new Map(p.get("draft-items").children.map(row => [row.dataset.sid, row.children[0]]));
  await p.confirm("draft-submit", false);
  assert.deepEqual(p.draft(), before);
  assert.deepEqual(p.posts, []);
  assert.deepEqual(p.errors, []);
  const dialog = p.dialogs.at(-1);
  return {dialog, rows, check(sid, pattern) {
    const line = rows.get(sid).textContent;
    assert.match(line, pattern);
    assert.ok(dialog.includes(line), "confirmation must include the same player's full review: " + line);
  }};
}

const backup = {
  id: "a".repeat(32), valid: true, version: 1, created_at: "2026-12-20T22:02:40Z",
  group_count: 3, player_count: 2,
};
const backupLines = p => p.get("backup-items").children.map(row =>
  [row.textContent, ...row.children.map(node => node.textContent)].join(" "));
const backupReads = p => p.reads.filter(key => key === "groups/backups").length;
async function openBackups(p) {
  const panel = p.get("backup-panel");
  panel.open = true;
  await panel.ontoggle();
}

test("backups: lazy list, safe summaries, damaged entries and empty refresh", async () => {
  const p = await page();
  assert.equal(backupReads(p), 0);
  p.server.backups = () => ({backups: [
    {...backup, payload: "private-data", username: "private-name"},
    {id: "b".repeat(32), valid: false, message: "private-error"},
  ]});
  await openBackups(p);
  assert.match(p.get("backup-status").textContent, /2 份备份/);
  const lines = backupLines(p);
  assert.match(lines[0], /3 个群.*2 位玩家.*v1.*#aaaaaaaa/);
  assert.match(lines[1], /#bbbbbbbb.*校验失败/);
  assert.doesNotMatch(lines.join(" "), /private|a{32}/);
  p.server.backups = () => ({backups: []});
  await p.get("backup-refresh").onclick();
  assert.deepEqual(backupLines(p), []);
  assert.match(p.get("backup-status").textContent, /暂无/);
  assert.equal(p.get("backup-create").disabled, false);
  assert.equal(backupReads(p), 2);
  assert.deepEqual(p.posts, []);
});

test("backups: create sends only an empty object and holds the draft lock until verified read-back", async () => {
  const p = await page();
  p.check(x);
  p.server.backups = () => ({backups: []});
  await openBackups(p);
  const reads = p.reads.slice();
  let saved, listed;
  p.server.save = () => new Promise(resolve => { saved = resolve; });
  p.server.backups = () => new Promise(resolve => { listed = resolve; });
  const create = p.get("backup-create"), refresh = p.get("backup-refresh");
  const pending = create.onclick();
  assert.ok(create.disabled && refresh.disabled && p.unload());
  await create.onclick();
  await refresh.onclick();
  p.toggle(p.box("D"));
  assert.deepEqual(p.draft(), []);
  saved({ok: true, backup});
  await new Promise(resolve => setImmediate(resolve));
  assert.ok(p.get("monitored-panel").inert && p.unload());
  await create.onclick();
  listed({backups: [backup]});
  await pending;
  assert.deepEqual(p.posts, [{endpoint: "groups/backups", payload: {}}]);
  assert.deepEqual(p.reads, [...reads, "groups/backups"]);
  assert.match(p.get("backup-status").textContent, /已创建.*#aaaaaaaa.*1 份/);
  assert.equal(backupLines(p).length, 1);
  assert.ok(!p.unload() && !create.disabled && !refresh.disabled);
  p.toggle(p.box("D"));
  assert.equal(p.draft().length, 1);
  assert.ok(create.disabled);
});

test("backups: list refresh preserves hidden edits, independent batches, typed input and mapping", async () => {
  const p = await page();
  editMixed(p);
  const draft = p.draft(), visible = p.visible();
  p.server.backups = () => ({backups: [backup]});
  await openBackups(p);
  const create = p.get("backup-create");
  assert.match(p.get("backup-guard").textContent, /草稿/);
  await create.onclick();
  await p.get("backup-refresh").onclick();
  assert.deepEqual(p.draft(), draft);
  assert.deepEqual(p.visible(), visible);
  await p.confirm("draft-clear");
  assert.equal(create.disabled, false);
  p.ui.delGroup("C");
  assert.ok(create.disabled);
  await create.onclick();
  assert.match(p.get("draft-count").textContent, /1 批/);
  p.get("draft-undo").onclick();
  p.input("quick-ids", x);
  assert.ok(create.disabled);
  await create.onclick();
  assert.equal(p.get("quick-ids").value, x);
  p.input("quick-ids", "");
  await p.openMapping();
  p.input("cfg-mapping", "private-mapping");
  assert.ok(create.disabled);
  await create.onclick();
  assert.equal(p.get("cfg-mapping").value, "private-mapping");
  p.input("cfg-mapping", "");
  assert.equal(create.disabled, false);
  assert.deepEqual(p.posts, []);
});

test("backups: unresolved relationship submission blocks creation after the draft is cleared", async () => {
  const p = await page();
  p.server.backups = () => ({backups: []});
  await openBackups(p);
  p.ui.delGroup("C");
  p.server.save = () => { throw new Error("lost"); };
  await p.confirm();
  await p.confirm("draft-clear");
  assert.match(p.get("backup-guard").textContent, /重新读取/);
  await p.get("backup-create").onclick();
  assert.equal(p.posts.length, 1);
  await p.get("draft-read").onclick();
  assert.equal(p.get("backup-create").disabled, false);
});

test("backups: permission and protocol failures remove stale rows and reveal no diagnostics", async () => {
  const p = await page();
  p.server.backups = () => ({backups: [backup]});
  await openBackups(p);
  for (const [reply, message] of [
    [() => { throw {response: {status: 403, data: "private-path"}}; }, /登录/],
    [() => ({error: "private-error", backups: [backup]}), /失败/],
    [() => ({backups: [backup, {id: "private-path", valid: false}]}), /失败/],
    [() => ({backups: [{...backup, player_count: -1}]}), /失败/],
    [() => ({backups: [{...backup, created_at: "private-time"}]}), /失败/],
    [() => ({backups: [backup, backup]}), /失败/],
  ]) {
    p.server.backups = reply;
    await p.get("backup-refresh").onclick();
    assert.match(p.get("backup-status").textContent, message);
    assert.doesNotMatch(p.get("backup-status").textContent, /private/);
    assert.deepEqual(backupLines(p), []);
    assert.ok(p.get("backup-create").disabled);
    await p.get("backup-create").onclick();
  }
  assert.deepEqual(p.posts, []);
  assert.deepEqual(p.errors, []);
});

test("backups: rejected or uncertain creates and failed read-back never replay writes", async () => {
  for (const [save, message, reads] of [
    [() => { throw {statusCode: 401, message: "private-user"}; }, /登录/, 1],
    [() => { throw {response: {status: 409, data: "private-conflict"}}; }, /被拒绝/, 1],
    [() => { throw new Error("private-network"); }, /结果未知.*勿重复/, 1],
    [() => ({ok: true, backup: {valid: true, id: "private-id"}}), /结果未知/, 1],
    [() => ({ok: true, backup}), /已创建.*核对失败.*勿重复/, 2],
  ]) {
    const p = await page();
    p.server.backups = () => ({backups: []});
    await openBackups(p);
    p.server.save = save;
    await p.get("backup-create").onclick();
    assert.match(p.get("backup-status").textContent, message);
    assert.doesNotMatch(p.get("backup-status").textContent, /private/);
    assert.ok(p.get("backup-create").disabled && !p.unload());
    await p.get("backup-create").onclick();
    assert.equal(backupReads(p), reads);
    p.server.backups = () => ({backups: [backup]});
    await p.get("backup-refresh").onclick();
    assert.equal(p.posts.length, 1);
    assert.equal(p.get("backup-create").disabled, false);
    assert.equal(backupLines(p).length, 1);
    assert.deepEqual(p.errors, []);
  }
});

test("backups: overlapping reads coalesce and detached pages cannot publish stale results", async () => {
  const p = await page();
  let finish;
  p.server.backups = () => new Promise(resolve => { finish = resolve; });
  const pending = openBackups(p);
  await p.get("backup-refresh").onclick();
  assert.equal(backupReads(p), 1);
  await p.render();
  p.server.backups = () => ({backups: []});
  await openBackups(p);
  finish({backups: [backup]});
  await pending;
  assert.deepEqual(backupLines(p), []);
  assert.match(p.get("backup-status").textContent, /暂无/);
});

function restoreReply() {
  const binding = {added: 0, removed: 0, renamed: 0};
  const state = {registered: true, primary: [x], push: [], session: true, monitor: null, achievement: true};
  return {
    ok: true, token: "c".repeat(64), expires_in: 180,
    preview: {
      changed: true,
      players: [
        {steamid: x, before: {primary: "10", routes: ["20"]}, after: {primary: "20", routes: ["open_ABC"]},
          added: ["open_ABC"], removed: ["20"], bindings: {...binding, renamed: 1, nickname: "private-nick"}},
        {steamid: y, before: {primary: "20", routes: null}, after: {primary: null, routes: null},
          added: [], removed: [], bindings: {...binding, removed: 1}},
      ],
      groups: [
        {group_id: "10", before: state, after: null, session_changed: true},
        {group_id: "20", before: {...state, primary: [y], push: [x]},
          after: {...state, monitor: false, achievement: null}, session_changed: false},
        {group_id: "open_ABC", before: null, after: {...state, registered: false, primary: [], push: [x]},
          session_changed: true, session: "private-session"},
      ],
      high_impact: {removed_groups: 1, switched: 1, stopped: 1, removed_routes: 1, removed_bindings: 1, changed_sessions: 2},
      issues: [{code: "disabled", group_id: "20", message: "private-message"}],
    },
  };
}

const restoreButton = p => p.get("backup-items").children[0].children.at(-1);
const restoreLines = p => p.get("draft-items").children.map(row => row.textContent).join("\n");
async function restorePage() {
  const p = await page();
  p.server.backups = () => ({backups: [backup, {id: "d".repeat(32), valid: false}]});
  p.server.save = () => p.posts.at(-1).endpoint === "groups/backups/preview" ? restoreReply() : {ok: true};
  // Advance only the credential deadline; no real clock waits or background requests.
  const timers = new Set();
  p.ui.setTimeout = (callback, delay) => {
    const timer = {callback, delay};
    timers.add(timer);
    return timer;
  };
  p.ui.clearTimeout = timer => timers.delete(timer);
  p.timers = timers;
  await openBackups(p);
  return p;
}

test("restore: only valid rows offer preview and declining confirmation preserves the cancellable review", async () => {
  const p = await restorePage();
  assert.equal(p.get("backup-items").children[1].children.length, 0);
  p.input("monitor-search", "Beta");
  assert.deepEqual(p.visible(), [y]);
  await restoreButton(p).onclick();
  assert.deepEqual(p.posts, [{endpoint: "groups/backups/preview", payload: {backup_id: backup.id}}]);
  assert.ok(p.get("draft-review").open && p.unload());
  assert.match(p.get("draft-count").textContent, /恢复预览.*未写入/);
  assert.equal(p.get("draft-items").children[0].className, "draft-warning");
  const lines = restoreLines(p);
  assert.match(lines, /高影响：移除群 1.*停止监控 1.*切主 1.*移除分发 1.*移除绑定 1.*投递会话变化 2/);
  assert.match(lines, new RegExp(x + ".*主群 10，分发 20 → 主群 20，分发 open_ABC.*备注变更 1"));
  assert.match(lines, new RegExp(y + ".*主群 20.*→ 无监控.*移除 1"));
  assert.match(lines, /群 10.*→ 不存在.*投递会话变化/);
  assert.match(lines, /群 20.*监控 默认，成就 开.*→.*监控 关，成就 默认/);
  assert.match(lines, /群 open_ABC.*不存在 → 仅分发/);
  assert.match(lines, /恢复后需关注：监控已停用.*群 20/);
  assert.doesNotMatch(lines + vm.runInContext("JSON.stringify(groupBatch)", p.ui), /private|c{64}/);
  assert.ok(p.get("quick-input").inert && p.get("advanced-import").inert && p.get("monitored-panel").inert);
  assert.ok(!p.get("draft-submit").disabled && p.get("backup-create").disabled && restoreButton(p).disabled);
  await p.confirm("draft-submit", false);
  await restoreButton(p).onclick();
  assert.equal(p.dialogs.length, 1);
  assert.match(p.dialogs[0], /整批替换.*[\s\S]*先保存恢复前备份/);
  for (const line of lines.split("\n")) assert.ok(p.dialogs[0].includes(line));
  assert.doesNotMatch(p.dialogs[0], /private|c{64}/);
  assert.equal(restoreLines(p), lines);
  assert.equal(p.posts.length, 1);
  await p.get("draft-undo").onclick();
  assert.deepEqual(p.posts[1], {endpoint: "groups/backups/cancel",
    payload: {backup_id: backup.id, token: restoreReply().token}});
  assert.equal(p.posts.length, 2);
  assert.match(p.get("draft-status").textContent, /已取消.*未提交/);
  assert.equal(p.timers.size, 0);
  assert.ok(!p.unload() && !restoreButton(p).disabled && p.get("draft-review").hidden);
  assert.deepEqual(p.visible(), [y]);
});

test("restore: filters cannot bypass an existing draft, independent batch or unsaved inputs", async () => {
  const p = await restorePage();
  const button = restoreButton(p);
  p.check(x);
  p.toggle(p.box("D"));
  p.input("monitor-search", "Beta");
  const before = p.draft();
  assert.ok(button.disabled);
  await button.onclick();
  assert.deepEqual(p.draft(), before);
  p.get("draft-undo").onclick();
  p.ui.delGroup("C");
  await button.onclick();
  assert.match(p.get("draft-count").textContent, /整群删除/);
  p.get("draft-undo").onclick();
  p.input("quick-ids", x);
  await button.onclick();
  assert.equal(p.get("quick-ids").value, x);
  p.input("quick-ids", "");
  await p.openMapping();
  p.input("cfg-mapping", "private-mapping");
  await button.onclick();
  assert.deepEqual(p.posts, []);
  assert.equal(p.get("cfg-mapping").value, "private-mapping");
});

test("restore: no change, invalid data and permission failures do not stage or echo server fields", async () => {
  const p = await restorePage();
  const unchanged = restoreReply();
  Object.assign(unchanged, {token: null, expires_in: 0});
  Object.assign(unchanged.preview, {changed: false, players: [], groups: [], issues: []});
  for (const key of Object.keys(unchanged.preview.high_impact)) unchanged.preview.high_impact[key] = 0;
  const bad = restoreReply();
  bad.preview.groups[0].before.session = "private-session";
  for (const [reply, message] of [
    [() => unchanged, /无需恢复/],
    [() => bad, /失败/],
    [() => ({...restoreReply(), token: "private-token"}), /失败/],
    [() => ({ok: false, error: "private-error"}), /失败/],
    [() => { throw {statusCode: 409, message: "private-conflict"}; }, /冲突/],
    [() => { throw {response: {status: 401, data: "private-admin"}}; }, /登录/],
    [() => { throw new Error("private-path"); }, /失败/],
  ]) {
    p.server.save = reply;
    await restoreButton(p).onclick();
    const status = p.get("backup-status").textContent;
    assert.match(status, message);
    assert.doesNotMatch(status + restoreLines(p), /private|c{64}/);
    assert.ok(!p.unload() && !restoreButton(p).disabled && p.get("draft-review").hidden);
  }
  assert.ok(p.posts.every(post => post.endpoint === "groups/backups/preview"));
  assert.equal(p.timers.size, 0);
  assert.deepEqual(p.errors, []);
});

test("restore: expiry clears only its own preview across redraws without sending a request", async () => {
  const p = await restorePage();
  await restoreButton(p).onclick();
  const [timer] = p.timers;
  assert.ok(timer.delay > 0 && timer.delay <= 180000);
  await p.render();
  assert.match(p.get("draft-undo").textContent, /取消恢复预览/);
  timer.callback();
  assert.match(p.get("draft-status").textContent, /过期.*未提交/);
  assert.ok(p.get("draft-review").hidden && !p.unload());
  p.check(x);
  p.toggle(p.box("D"));
  timer.callback();
  assert.equal(p.draft().length, 1);
  assert.equal(p.posts.length, 1);
});

test("restore: double clicks, cancellation conflict and lost replies never send a second cancellation", async () => {
  for (const [error, message] of [
    [{response: {status: 409, data: "private-conflict"}}, /过期或失效/],
    [new Error("private-network"), /取消结果未核实/],
  ]) {
    const p = await restorePage();
    let finish, fail;
    p.server.save = () => new Promise(resolve => { finish = resolve; });
    const pending = restoreButton(p).onclick();
    await restoreButton(p).onclick();
    assert.equal(p.posts.length, 1);
    finish(restoreReply());
    await pending;
    p.server.save = () => new Promise((resolve, reject) => { fail = reject; });
    const cancel = p.get("draft-undo").onclick();
    await p.get("draft-clear").onclick();
    await p.get("draft-undo").onclick();
    fail(error);
    await cancel;
    assert.deepEqual(p.posts.map(post => post.endpoint), ["groups/backups/preview", "groups/backups/cancel"]);
    assert.match(p.get("draft-status").textContent, message);
    assert.doesNotMatch(p.get("draft-status").textContent, /private|c{64}/);
    assert.ok(!p.unload() && !restoreButton(p).disabled);
    assert.equal(p.timers.size, 0);
  }
});

test("restore: stale list buttons and responses for detached views cannot stage changes", async () => {
  const p = await restorePage();
  const stale = restoreButton(p);
  await p.get("backup-refresh").onclick();
  await stale.onclick();
  assert.deepEqual(p.posts, []);
  let finish;
  p.server.save = () => new Promise(resolve => { finish = resolve; });
  const pending = restoreButton(p).onclick();
  await p.render();
  finish(restoreReply());
  await pending;
  assert.ok(!p.unload() && p.get("draft-review").hidden);
  assert.equal(p.timers.size, 0);
  assert.equal(p.posts.length, 1);
});

const protection = {...backup, id: "e".repeat(32), player_count: 3};
const unaffected = {sid: "76561198000000003"};
const restoredGroups = () => ({"20": [{sid: x}], "30": [unaffected], open_ABC: [{sid: x, is_push_group: true}]});
const restoreSuccess = () => ({ok: true, preview: restoreReply().preview, before_backup: protection});
const confirmWrites = p => p.posts.filter(post => post.endpoint === "groups/backups/confirm");

async function preparedRestore() {
  const p = await restorePage();
  p.server.groups = {"10": [{sid: x}], "20": [{sid: y}, {sid: x, is_push_group: true}], "30": [unaffected]};
  await p.render();
  await openBackups(p);
  await restoreButton(p).onclick();
  p.server.save = () => {
    p.server.groups = restoredGroups();
    p.server.backups = () => ({backups: [protection, backup]});
    return restoreSuccess();
  };
  return p;
}

test("restore: one explicit confirmation sends only credentials, then verifies fresh roles and protection", async () => {
  const p = await preparedRestore();
  const [timer] = p.timers;
  let release;
  const save = p.server.save;
  p.server.save = () => new Promise(resolve => { release = () => resolve(save()); });
  const start = p.reads.length;
  const submit = p.get("draft-submit");
  const pending = submit.onclick();
  assert.ok(submit.disabled);
  await submit.onclick();
  assert.equal(p.dialogs.length, 1);
  assert.equal(confirmWrites(p).length, 0);
  p.decide(true);
  await new Promise(resolve => setImmediate(resolve));
  timer.callback();
  assert.equal(p.timers.size, 0);
  assert.ok(p.unload() && p.get("monitored-panel").inert);
  await submit.onclick();
  await p.get("draft-undo").onclick();
  await p.get("draft-read").onclick();
  assert.equal(p.reads.length, start);
  assert.deepEqual(confirmWrites(p), [{endpoint: "groups/backups/confirm",
    payload: {backup_id: backup.id, token: restoreReply().token, confirmed: true}}]);
  release();
  await pending;
  const reads = p.reads.slice(start);
  for (const key of ["groups", "bindings", "groups/backups", "groups/names"])
    assert.equal(reads.filter(k => k === key).length, 1, key);
  assert.match(p.get("draft-status").textContent, /恢复完成.*恢复前备份 #eeeeeeee/);
  assert.match(backupLines(p)[0], /#eeeeeeee/);
  assert.deepEqual(p.visible(), [x, unaffected.sid]);
  assert.equal(p.get("draft-read").hidden, true);
  assert.ok(p.get("draft-review").hidden && submit.disabled && !p.unload());
  assert.equal(p.posts.length, 2);
  assert.deepEqual(p.errors, []);
});

test("restore: expiry during the dialog or after a suspended timer prevents all writes", async () => {
  for (const delayed of [false, true]) {
    const p = await preparedRestore();
    const pending = p.get("draft-submit").onclick();
    if (delayed) p.ui.Date = {now: () => Date.now() + 181000};
    else [...p.timers][0].callback();
    p.decide(true);
    await pending;
    assert.match(p.get("draft-status").textContent, /已过期.*未提交/);
    assert.equal(p.posts.length, 1);
    assert.equal(p.timers.size, 0);
    assert.ok(!p.unload());
  }
});

test("restore: server conflict or lost permission retires the preview and requires read-only reconciliation", async () => {
  for (const status of [409, 403]) {
    const p = await preparedRestore();
    p.server.save = () => { throw {response: {status, data: "private-conflict"}}; };
    const reads = p.reads.length;
    await p.confirm();
    assert.equal(p.reads.length, reads);
    assert.match(p.get("draft-status").textContent, status === 409 ? /冲突/ : /登录/);
    assert.doesNotMatch(p.get("draft-status").textContent, /private/);
    assert.ok(p.get("draft-review").hidden && p.get("draft-submit").disabled && restoreButton(p).disabled);
    await p.get("draft-submit").onclick();
    await p.get("draft-read").onclick();
    assert.match(p.get("draft-status").textContent, /原预览已失效/);
    assert.ok(!restoreButton(p).disabled);
    assert.equal(p.posts.length, 2);
  }
});

test("restore: lost or inconsistent receipts never revive a credential or infer success from matching groups", async () => {
  for (const fault of ["lost", "wrong-preview", "same-id", "invalid-copy", "server-error"]) {
    const p = await preparedRestore();
    const save = p.server.save;
    p.server.save = () => {
      const receipt = save();
      if (fault === "lost") throw new Error("private-lost");
      if (fault === "server-error") throw {response: {status: 500, data: {status: "error", message: "private-path"}}};
      if (fault === "wrong-preview") receipt.preview.players[0].after.primary = "99";
      if (fault === "same-id") receipt.before_backup = backup;
      if (fault === "invalid-copy") receipt.before_backup = {...protection, valid: false};
      return receipt;
    };
    const reads = p.reads.length;
    await p.confirm();
    assert.equal(p.reads.length, reads);
    assert.match(p.get("draft-status").textContent, /结果未知.*勿重复/);
    assert.ok(p.unload() && p.get("draft-review").hidden && p.get("draft-submit").disabled);
    assert.doesNotMatch(vm.runInContext("JSON.stringify(groupCommit)", p.ui), /private|c{64}/);
    await p.get("draft-submit").onclick();
    await p.get("draft-read").onclick();
    assert.match(p.get("draft-status").textContent, /目标一致.*人工核对/);
    assert.doesNotMatch(p.get("draft-status").textContent, /恢复完成|private/);
    assert.equal(p.posts.length, 2);
    assert.deepEqual(p.visible(), [x, unaffected.sid]);
  }
});

test("restore: failed read-back or drift preserves read-only recovery across redraws without resubmission", async () => {
  for (const fault of ["read", "list", "missing-copy", "wrong-count", "wrong-role"]) {
    const p = await preparedRestore();
    const save = p.server.save;
    p.server.save = () => {
      const receipt = save();
      if (fault === "read") p.server.readError = "private-read";
      if (fault === "list") p.server.backups = () => { throw new Error("private-list"); };
      if (fault === "missing-copy") p.server.backups = () => ({backups: [backup]});
      if (fault === "wrong-count") p.server.backups = () => ({backups: [backup, {...protection, player_count: 4}]});
      if (fault === "wrong-role") {
        p.server.groups["20"][0].is_push_group = true;
        p.server.groups.open_ABC[0].is_push_group = false;
      }
      return receipt;
    };
    await p.confirm();
    assert.match(p.get("draft-status").textContent, /恢复已提交.*(回读失败|不一致).*勿重复/);
    assert.doesNotMatch(p.get("draft-status").textContent, /private/);
    assert.ok(p.get("draft-review").hidden && !p.get("draft-read").hidden);
    assert.ok(p.get("monitored-panel").inert && p.get("draft-submit").disabled);
    assert.ok(p.visible().includes(y));
    p.server.readError = null;
    p.server.backups = () => ({backups: [protection, backup]});
    p.server.groups = restoredGroups();
    await p.render();
    assert.match(p.get("draft-read").textContent, /关系和备份/);
    await p.get("draft-submit").onclick();
    await p.get("draft-read").onclick();
    assert.match(p.get("draft-status").textContent, /恢复完成.*#eeeeeeee/);
    assert.equal(p.posts.length, 2);
    assert.ok(!p.get("monitored-panel").inert);
  }
});

const healthReport = (...issues) => ({group_count: 3, player_count: 2, issues});
const healthLines = p => Array.from(p.get("health-items").children,
  row => row.children.map(cell => cell.textContent).join(" "));

test("health: on-demand report includes filtered-out relationships and never changes a draft", async () => {
  const p = await page();
  p.check(x);
  p.toggle(p.box("D"));
  p.input("monitor-search", "Beta");
  const before = p.draft(), reads = p.reads.slice();
  assert.ok(!reads.includes("groups/health"));
  p.server.health = () => healthReport(
    {code: "orphan_push", group_id: "C", steamid: x},
    {code: "duplicate_primary", group_id: "A", steamid: x},
    {code: "multiple_primaries", group_id: "B", steamid: x},
    {code: "duplicate_push", group_id: "B", steamid: y},
    {code: "primary_as_push", group_id: "A", steamid: x},
    {code: "invalid_session", group_id: "C"},
    {code: "disabled", group_id: "A"},
    {code: "capacity_full", group_id: "B", size: 2, limit: 2},
    {code: "capacity_exceeded", group_id: "C", size: 4, limit: 3},
    {code: "left_group", group_id: "A"},
    {code: "directory_unknown", group_id: "B"},
  );
  await p.get("health-check").onclick();
  assert.deepEqual(p.reads, [...reads, "groups/health"]);
  assert.equal(p.get("health-report").hidden, false);
  assert.equal(p.get("health-report").open, true);
  assert.match(p.get("health-status").textContent, /已保存.*不含草稿.*3 个群.*2 位玩家.*11 项/);
  const lines = healthLines(p);
  assert.match(lines[0], /孤立分发.*群 C.*Alpha/);
  assert.ok(lines[0].includes(x));
  assert.match(lines[1], /重复主监控.*群 A/);
  assert.match(lines[2], /多个主群.*群 B/);
  assert.match(lines[3], /重复分发.*Beta/);
  assert.match(lines[4], /主群同时.*分发/);
  assert.match(lines[5], /会话.*失效/);
  assert.match(lines[6], /停用/);
  assert.match(lines[7], /已满.*群 B.*2 \/ 2/);
  assert.match(lines[8], /超限.*群 C.*4 \/ 3/);
  assert.match(lines[9], /已退群.*群 A/);
  assert.match(lines[10], /目录未知.*群 B/);
  assert.doesNotMatch(lines[10], /已退群/);
  assert.deepEqual(p.visible(), [y]);
  assert.deepEqual(p.draft(), before);
  assert.deepEqual(p.posts, []);
  assert.deepEqual(p.dialogs, []);
  p.get("draft-undo").onclick();
  assert.deepEqual(p.draft(), []);
});

test("health: refresh replaces stale issues and distinguishes healthy from empty", async () => {
  const p = await page();
  const check = p.get("health-check");
  p.server.health = () => healthReport({code: "orphan_push", group_id: "D", steamid: "76561198000000003"});
  await check.onclick();
  assert.match(healthLines(p)[0], /76561198000000003/);
  p.server.health = () => healthReport();
  await check.onclick();
  assert.match(p.get("health-status").textContent, /未发现异常/);
  assert.deepEqual(healthLines(p), []);
  assert.equal(p.get("health-report").hidden, true);
  p.server.health = () => ({group_count: 0, player_count: 0, issues: []});
  await check.onclick();
  assert.match(p.get("health-status").textContent, /暂无监控关系/);
  assert.equal(p.reads.filter(key => key === "groups/health").length, 3);
  assert.deepEqual(p.posts, []);
});

test("health: rejected and malformed responses clear old results without leaking errors or losing edits", async () => {
  const p = await page();
  p.check(x);
  p.toggle(p.box("D"));
  const before = p.draft(), check = p.get("health-check");
  p.server.health = () => healthReport({code: "disabled", group_id: "A"});
  await check.onclick();
  for (const [reply, message] of [
    [() => { throw new Error("private-network"); }, /失败.*重试/],
    [() => { throw {response: {status: 401, data: "private-user"}}; }, /登录/],
    [() => ({...healthReport(), error: "private-error"}), /失败/],
    [() => ({issues: []}), /失败/],
  ]) {
    p.server.health = reply;
    await check.onclick();
    assert.match(p.get("health-status").textContent, message);
    assert.doesNotMatch(p.get("health-status").textContent, /private|未发现异常/);
    assert.deepEqual(healthLines(p), []);
    assert.equal(p.get("health-report").hidden, true);
    assert.equal(check.disabled, false);
    assert.deepEqual(p.draft(), before);
  }
  p.server.health = () => healthReport();
  await check.onclick();
  assert.match(p.get("health-status").textContent, /未发现异常/);
  await cancelReview(p);
});

test("health: a pending check is single-flight and cannot populate a replacement page", async () => {
  const p = await page();
  let finish;
  p.server.health = () => new Promise(resolve => { finish = resolve; });
  const check = p.get("health-check");
  const first = check.onclick();
  assert.equal(check.disabled, true);
  await check.onclick();
  assert.equal(p.reads.filter(key => key === "groups/health").length, 1);
  await p.render();
  p.server.health = () => healthReport();
  await p.get("health-check").onclick();
  finish(healthReport({code: "left_group", group_id: "A"}));
  await first;
  assert.match(p.get("health-status").textContent, /未发现异常/);
  assert.deepEqual(healthLines(p), []);
});

test("health: relationship read-back invalidates an earlier in-flight report", async () => {
  const p = await page();
  p.check(x);
  p.toggle(p.box("D"));
  let finish;
  p.server.health = () => new Promise(resolve => { finish = resolve; });
  const first = p.get("health-check").onclick();
  await p.confirm();
  finish(healthReport({code: "left_group", group_id: "B"}));
  await first;
  assert.equal(p.posts.length, 1);
  assert.match(p.get("health-status").textContent, /重新检查/);
  assert.deepEqual(healthLines(p), []);
  assert.equal(p.get("health-check").disabled, false);
});

test("preview: adding a route shows retained distribution before and after", async () => {
  const p = await page();
  p.check(x);
  p.toggle(p.box("D"));
  const review = await cancelReview(p);
  assert.doesNotMatch(review.rows.get(x).textContent, /切主|停止监控/);
  review.check(x, /主群\s*A.*分发\s*B.*→.*主群\s*A.*分发\s*B、D/);
});

test("preview: switching to B warns about losing A only while keep-old is off", async () => {
  const p = await page();
  p.check(x);
  p.toggle(p.get("keep-old"));
  p.route("B").children.find(button => button.textContent === "设为主群").onclick();
  const dropped = await cancelReview(p);
  p.toggle(p.get("keep-old"));
  const kept = await cancelReview(p);
  p.get("draft-undo").onclick();
  const restored = await cancelReview(p);
  assert.deepEqual(p.draft().map(row => row.keepOld), [false]);
  assert.equal(restored.dialog, dropped.dialog);
  assert.match(dropped.rows.get(x).className, /draft-warning/);
  dropped.check(x, /主群\s*A.*分发\s*B.*→.*主群\s*B.*(?:无分发|分发\s*无).*A.*不再接收/);
  assert.doesNotMatch(kept.rows.get(x).textContent, /移除原主群|不再接收/);
  kept.check(x, /主群\s*A.*分发\s*B.*→.*主群\s*B.*分发\s*A/);
});

test("preview: a sole candidate is not a confirmed successor or a stop", async () => {
  const p = await page();
  p.pick("A");
  p.check(x);
  p.get("remove-players").onclick();
  const review = await cancelReview(p);
  assert.doesNotMatch(review.rows.get(x).textContent, /切主至|停止监控|清理绑定/);
  assert.match(review.rows.get(x).textContent, /移除原主群/);
  review.check(x, /候选.*B/);
  review.check(x, /(?:服务端|服务器).*(?:判定|决定|确定|选择)/);
});

test("preview: retained old primary stays separate from the automatic candidate list", async () => {
  const p = await page();
  p.check(x);
  p.toggle(p.box("D"));
  p.route("A").children.find(button => button.textContent === "移除主群").onclick();
  p.toggle(p.get("keep-old"));
  const review = await cancelReview(p);
  review.check(x, /候选：B、D；其余候选仍作分发.*保留分发 A/);
  assert.doesNotMatch(review.rows.get(x).className, /draft-warning/);
  assert.doesNotMatch(review.dialog, /移除原主群|不再接收|切主至/);
});

test("preview: rejected automatic promotion keeps the draft without forcing B or retrying", async () => {
  const p = await page();
  p.pick("A");
  p.check(x);
  p.get("remove-players").onclick();
  const before = p.draft();
  p.server.save = () => ({ok: false, error: "没有可晋升的主监控群"});
  await p.confirm();
  assert.equal(p.posts.length, 1);
  assert.equal(p.posts[0].endpoint, "groups/delete-batch");
  assert.equal(p.posts[0].payload.preferred, undefined);
  assert.deepEqual(p.posts[0].payload.per_player, {[x]: ["A"]});
  assert.match(p.get("draft-status").textContent, /没有可晋升的主监控群/);
  assert.deepEqual(p.draft(), before);
});

test("preview: undoing a full stop restores the earlier edit and clears the warning", async () => {
  const p = await page();
  p.check(x);
  p.toggle(p.box("D"));
  const before = p.draft();
  p.get("remove-players").onclick();
  const stopped = await cancelReview(p);
  assert.match(stopped.rows.get(x).className, /draft-warning/);
  assert.match(p.get("draft-summary").textContent, /停止监控\s*1\s*人/);
  p.get("draft-undo").onclick();
  assert.deepEqual(p.draft(), before);
  const resumed = await cancelReview(p);
  assert.match(p.get("draft-summary").textContent, /停止监控\s*0\s*人/);
  assert.doesNotMatch(resumed.rows.get(x).className, /draft-warning/);
  assert.doesNotMatch(resumed.dialog, /清理绑定|停止监控\s*1\s*人/);
  assert.match(stopped.dialog.split("Alpha")[0], /停止监控\s*1\s*人/);
  stopped.check(x, /主群\s*A.*分发\s*B.*→.*无监控.*(?:无分发|分发\s*无).*清理绑定/);
});

test("preview: mixed review identifies the hidden player and keeps both route sets separate", async () => {
  const p = await page();
  editMixed(p);
  assert.deepEqual(p.visible(), [y]);
  const review = await cancelReview(p);
  assert.equal(review.rows.size, 2);
  assert.match(p.get("draft-count").textContent, /2 位玩家.*筛选外 1 位/);
  assert.match(p.get("draft-summary").textContent, /切主\s*1\s*人/);
  assert.doesNotMatch(review.rows.get(y).textContent, /筛选外/);
  review.check(x, /筛选外.*Alpha/);
  review.check(x, /主群\s*A.*分发\s*B.*→.*主群\s*D.*分发\s*A/);
  review.check(y, /主群\s*B.*分发\s*C.*→.*主群\s*B.*分发\s*C、E/);
});

test("mixed draft: review includes hidden players, cancellation retains everything, double submit writes once", async () => {
  const p = await page();
  assert.ok(p.get("draft-submit").disabled);
  await p.get("draft-submit").onclick();
  assert.equal(p.dialogs.length, 0);
  editMixed(p);
  const before = p.draft();
  const entries = p.get("draft-items").children;
  assert.equal(entries.length, 2);
  assert.match(entries[0].children[0].textContent, /筛选外.*Alpha.*移除分发.*B.*切主至.*D.*原主群转分发/);
  assert.match(entries[1].children[0].textContent, /Beta.*新增分发.*E/);
  await p.confirm("draft-submit", false);
  assert.match(p.dialogs[0], /Alpha.*切主至.*D[\s\S]*Beta.*新增分发.*E/);
  assert.deepEqual(p.draft(), before);
  assert.equal(p.posts.length, 0);

  let finish;
  p.server.save = () => new Promise(resolve => { finish = resolve; });
  const submit = p.get("draft-submit").onclick;
  const done = submit();
  await submit();
  assert.equal(p.dialogs.length, 2);
  assert.ok(p.get("draft-submit").disabled);
  p.decide(true);
  await new Promise(resolve => setImmediate(resolve));
  await submit();
  p.get("draft-undo").onclick();
  assert.deepEqual(p.draft(), before);
  assert.equal(p.posts.length, 1);
  const [{endpoint, payload}] = p.posts;
  assert.equal(endpoint, "groups/change-batch");
  assert.deepEqual(payload.additions, {
    D: {platform: "bot", players: [x]}, E: {platform: "bot", players: [y]},
  });
  assert.deepEqual(payload.per_player, {[x]: ["B"], [y]: []});
  assert.deepEqual(payload.preferred, {[x]: "D"});
  assert.deepEqual(payload.keep_old_by_player, {[x]: true});
  assert.equal(p.reads.filter(r => r === "groups").length, 1);
  p.server.groups = {
    A: [{sid: x, is_push_group: true}], B: [{sid: y, steam_name: "Beta"}],
    C: groups.C, D: [{sid: x, steam_name: "Alpha"}], E: [{sid: y, is_push_group: true}],
  };
  finish({ok: true, added: 2, removed: 1, promoted: {[x]: "D"}});
  await done;
  assert.equal(p.posts.length, 1);
  assert.deepEqual(p.draft(), []);
  assert.ok(p.get("draft-undo").disabled && p.get("draft-submit").disabled);
  assert.equal(p.reads.filter(r => r === "groups").length, 2);
  assert.equal(p.reads.filter(r => r === "bindings").length, 2);
  assert.deepEqual(p.visible(), [y]);
  p.input("monitor-search", "");
  assert.match(p.player(x).children[0].children[1].children[1].textContent, /主群：D/);
  assert.match(p.get("draft-status").textContent, /已保存/);
});

test("review allows undoing one relation or one hidden player; clearing requires confirmation", async () => {
  const p = await page();
  editMixed(p);
  const undo = (pattern) => p.get("draft-items").children[0].children[1].children
    .find(button => pattern.test(button.textContent)).onclick();
  undo(/撤销移除 B/);
  assert.deepEqual(p.draft()[0].removed, []);
  assert.equal(p.draft()[0].preferred, "D");
  undo(/撤销该玩家/);
  assert.deepEqual(p.draft().map(row => row.sid), [y]);
  await p.confirm("draft-clear", false);
  assert.equal(p.draft().length, 1);
  await p.confirm("draft-clear");
  assert.deepEqual(p.draft(), []);
  assert.ok(p.get("draft-undo").disabled);
  assert.equal(p.posts.length, 0);
});

test("explicit save failure retains the original draft and error without retry", async () => {
  const p = await page();
  p.check(x);
  p.toggle(p.box("E"));
  const before = p.draft();
  p.server.save = () => ({ok: false, error: "写盘失败"});
  await p.confirm();
  assert.deepEqual(p.draft(), before);
  assert.equal(p.posts.length, 1);
  assert.equal(p.posts[0].endpoint, "groups/edit-routes");
  assert.equal(p.get("draft-submit").disabled, false);
  assert.match(p.get("draft-status").textContent, /写盘失败.*保留草稿/);
});

test("409 requires a read; changed snapshots remain visible and cannot be resubmitted", async () => {
  const p = await page();
  p.check(x);
  p.get("remove-players").onclick();
  const before = p.draft();
  p.server.save = () => { throw Object.assign(new Error("关系冲突"), {status: 409}); };
  await p.confirm();
  assert.match(p.dialogs[0], /停止监控并清理绑定/);
  assert.equal(p.posts[0].endpoint, "groups/delete-batch");
  assert.ok(p.get("draft-submit").disabled);
  p.server.groups = {...groups, E: [{sid: x, is_push_group: true}]};
  await p.get("draft-read").onclick();
  assert.deepEqual(p.draft(), before);
  const line = p.get("draft-items").children[0].children[0].textContent;
  assert.match(line, /原主群 A，分发 B → 无监控/);
  assert.match(line, /关系已变化：当前主群 A，分发 B、E/);
  await p.get("draft-submit").onclick();
  assert.equal(p.dialogs.length, 1);
  assert.equal(p.posts.length, 1);
  assert.deepEqual(p.draft(), before);
});

test("lost response blocks resubmission across redraws; read-only recovery never retries", async () => {
  const p = await page();
  editMixed(p);
  const before = p.draft();
  p.server.health = () => healthReport();
  await p.get("health-check").onclick();
  assert.match(p.get("health-status").textContent, /未发现异常/);
  p.server.save = () => { throw new Error("连接中断"); };
  await p.confirm();
  assert.match(p.get("draft-status").textContent, /结果未知.*连接中断/);
  assert.match(p.get("health-status").textContent, /重新检查/);
  await p.get("health-check").onclick();
  assert.ok(p.get("draft-submit").disabled);
  assert.match(p.get("draft-status").textContent, /结果未知/);
  await p.render();
  await p.get("draft-submit").onclick();
  assert.ok(p.get("draft-submit").disabled);
  assert.deepEqual(p.draft(), before);
  await p.get("draft-read").onclick();
  assert.equal(p.posts.length, 1);
  assert.deepEqual(p.draft(), before);
});

test("read failure after confirmed save never restores an already applied batch", async () => {
  const p = await page();
  editMixed(p);
  p.server.readError = "读取失败";
  await p.confirm();
  assert.deepEqual(p.draft(), []);
  assert.match(p.get("draft-status").textContent, /已保存，待刷新.*读取失败/);
  assert.ok(p.get("draft-submit").disabled && p.get("draft-undo").disabled);
  assert.equal(p.get("draft-read").hidden, false);
  p.server.readError = null;
  await p.get("draft-read").onclick();
  assert.ok(p.get("draft-read").hidden);
  assert.equal(p.posts.length, 1);
  assert.deepEqual(p.draft(), []);
});

test("directory changes while confirming invalidate the reviewed session before any write", async () => {
  const p = await page();
  p.check(x);
  p.toggle(p.box("E"));
  const before = p.draft();
  const done = p.get("draft-submit").onclick();
  assert.equal(p.dialogs.length, 1);
  p.server.directory = [..."ABCDE"].map(group);
  p.server.directory[4].session = "bot:GroupMessage:1_E";
  await p.refresh();
  p.decide(true);
  await done;
  assert.deepEqual(p.posts, []);
  assert.deepEqual(p.draft(), before);
  assert.match(p.get("draft-status").textContent, /会话已变化/);
});

test("recreated editor cannot resubmit a pending write or use stale data after acceptance", async () => {
  const p = await page();
  editMixed(p);
  let finish;
  p.server.save = () => new Promise(resolve => { finish = resolve; });
  const done = p.get("draft-submit").onclick();
  p.decide(true);
  await new Promise(resolve => setImmediate(resolve));
  await p.render();
  assert.ok(p.get("draft-submit").disabled);
  await p.get("draft-submit").onclick();
  assert.equal(p.posts.length, 1);
  finish({ok: true});
  await done;
  assert.deepEqual(p.draft(), []);
  assert.equal(p.get("draft-read").hidden, false);
  assert.ok(p.get("monitored-panel").inert);
  await p.get("draft-read").onclick();
  assert.equal(p.get("monitored-panel").inert, false);
  assert.equal(p.posts.length, 1);
});

test("a structured bridge rejection exposes the storage failure, not a network timeout", async () => {
  const p = await page();
  editMixed(p);
  const before = p.draft();
  p.server.save = () => {
    throw {response: {status: 500, data: {status: "error", ok: false, error: "写盘失败，已回滚"}}};
  };
  await p.confirm();
  assert.match(p.get("draft-status").textContent, /写盘失败，已回滚/);
  assert.equal(p.get("draft-submit").disabled, false);
  assert.deepEqual(p.draft(), before);
  assert.equal(p.posts.length, 1);
});

test("G7: independent imports, group mutations and bindings cannot write over a draft", async () => {
  const p = await page(), ui = p.ui;
  // Even a submit handler installed before staging must recheck the draft.
  ui.showBindModal(x);
  p.get("bind-qq").value = "account";
  p.get("quick-ids").value = y;
  p.input("quick-group", "D");
  editMixed(p);
  const before = p.draft();
  ui.selG("B");
  assert.match(p.get("group-detail-header").innerHTML, /群B/);
  const actions = [
    () => p.get("add-monitors").onclick(), () => p.get("delete-monitors").onclick(),
    () => ui.addGroup(), () => ui.delGroup("A"), () => ui.prepareGroupInput("B"),
    () => ui.showBindModal(y), () => p.get("bind-confirm").onclick(),
    () => ui.unbindQQ(y, "account"), () => ui.editBindNick(y, "account", "note"),
  ];
  for (const action of actions) {
    await action();
    assert.match(p.errors.pop(), /提交或撤销现有草稿/);
  }
  assert.deepEqual(p.posts, []);
  assert.deepEqual(p.dialogs, []);
  assert.deepEqual(p.draft(), before);
  assert.equal(p.get("quick-ids").value, y);
  assert.equal(p.get("quick-group").value, "D");
  assert.equal(p.get("bind-qq").value, "account");
});

test("G7: cancel navigation, switch views and refresh the directory without discarding edits", async () => {
  const p = await page();
  assert.equal(p.unload(), false);
  editMixed(p);
  const before = p.draft(), panel = p.get("monitored-panel");
  p.input("quick-group", group("D").session);
  p.get("quick-ids").value = x;
  const leaving = p.ui.navigateTo("test");
  assert.match(p.dialogs[0], /未提交.*保留/);
  await p.get("draft-submit").onclick();
  assert.equal(p.dialogs.length, 1);
  p.decide(false);
  await leaving;
  assert.equal(p.get("monitored-panel"), panel);
  await p.refresh();
  assert.deepEqual(p.draft(), before);
  const switching = p.ui.navigateTo("test");
  p.decide(true);
  await switching;
  assert.ok(p.get("test-sid-input"));
  assert.match(p.get("key-notice").textContent, /尚未配置/);
  assert.equal(p.reads.filter(endpoint => endpoint === keyPath).length, 1);
  assert.equal(p.unload(), true);
  await p.ui.navigateTo("groups");
  assert.deepEqual(p.draft(), before);
  assert.equal(p.get("quick-ids").value, x);
  assert.equal(p.get("quick-group").value, group("D").session);
  assert.equal(p.get("quick-input").open, true);
  await p.confirm("draft-clear");
  assert.equal(p.unload(), true, "typed input is still pending");
  p.get("quick-ids").value = "";
  p.input("quick-group", "");
  assert.equal(p.unload(), false);
  assert.deepEqual(p.posts, []);
});

const keyPath = "test/steam/keys";
const pollPath = "poll/diagnostics";
function pollReport(values = {}) {
  return {in_progress: false, last: null, next_poll_at: 1800000060, wait_seconds: 0, ...values};
}
function pollRound(values = {}) {
  return {source: "manual", started_at: 1800000000, finished_at: 1800000001,
    requested: 3, received: 3, processing_errors: 0, outcome: "success", reasons: [], ...values};
}
const keyRevision = "a".repeat(24);
function keyRow(number, values = {}) {
  return {
    number, health: "unknown", cooldown_seconds: 0, last_error: "", requests: 0,
    successes: 0, failures: 0, rate_limits: 0, in_flight: 0, cancelled: 0,
    consecutive_failures: 0, probe_wait_seconds: 0, ...values,
  };
}
function keyReport(values = {}) {
  return {revision: keyRevision, keys: [keyRow(1), keyRow(2)], probe_enabled: true, probe_busy: false, ...values};
}

async function keyPage(report = keyReport(), poll = pollReport()) {
  const p = await page();
  const timers = new Set();
  let now = 0;
  p.ui.performance = {now: () => now};
  p.ui.setTimeout = fn => { timers.add(fn); return fn; };
  p.ui.clearTimeout = fn => timers.delete(fn);
  p.tick = seconds => {
    now += seconds * 1000;
    for (const fn of [...timers]) { timers.delete(fn); fn(); }
    return timers.size;
  };
  p.reads.length = 0;
  p.server.report = () => report;
  p.server.poll = () => poll;
  p.keyRows = () => p.get("key-list").children;
  p.probe = index => p.keyRows()[index].children[3];
  p.notice = () => p.get("key-notice").textContent;
  p.reloadKeys = () => p.get("key-refresh").onclick();
  p.combined = () => p.get("test-steam-start").onclick();
  await p.ui.renderTest();
  return p;
}

test("poll panel: local countdown, failure reasons and next check require no periodic reads", async () => {
  const last = pollRound({source: "scheduled", outcome: "partial", received: 2,
    reasons: ["rate_limited", "missing_players"], url: "private-url"});
  const p = await keyPage(keyReport(), pollReport({last, wait_seconds: 60}));
  const run = p.get("poll-run");
  const stamp = ts => new Date(ts * 1000).toLocaleString("zh-CN", {hour12: false});
  assert.equal(p.get("poll-last").textContent, "定时轮询 · " + stamp(last.started_at));
  assert.equal(p.get("poll-next").textContent, stamp(1800000060));
  assert.match(p.get("poll-result").textContent, /部分失败.*2\/3/);
  assert.match(p.get("poll-reasons").textContent, /请求受限.*部分玩家未返回/);
  assert.equal(run.disabled, true);
  await run.onclick();
  assert.equal(p.tick(59), 1);
  assert.equal(run.textContent, "1 秒后可刷新");
  assert.equal(p.tick(1), 0);
  assert.equal(run.disabled, false);
  assert.deepEqual(p.reads, [keyPath, pollPath]);
  assert.deepEqual(p.posts, []);
});

test("poll panel: one empty POST locks all operations through readback, even on partial failure", async () => {
  const p = await keyPage();
  const run = p.get("poll-run");
  let finish, release;
  p.server.save = () => new Promise(resolve => { finish = resolve; });
  p.server.poll = () => new Promise(resolve => { release = resolve; });
  const pending = run.onclick();
  for (const button of [run, p.get("poll-read"), p.get("key-refresh"), p.probe(0), p.get("test-steam-start")]) {
    assert.equal(button.disabled, true);
    await button.onclick();
  }
  const result = pollRound({outcome: "partial", received: 1, reasons: ["network"]});
  finish({result, ok: false, wait_seconds: 60});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(run.disabled, true);
  await run.onclick();
  release(pollReport({last: result, wait_seconds: 58}));
  await pending;
  assert.deepEqual(p.posts, [{endpoint: "poll/refresh", payload: {}}]);
  assert.deepEqual(p.reads, [keyPath, pollPath, pollPath, keyPath]);
  assert.match(p.get("poll-notice").textContent, /手动刷新：部分失败/);
  assert.match(p.get("poll-reasons").textContent, /网络异常/);
  assert.equal(run.textContent, "58 秒后可刷新");
  assert.equal(p.get("poll-read").disabled, false);
});

test("poll panel: ambiguous, throttled and conflicting writes read back once without replay", async () => {
  for (const [code, hint] of [[500, /结果未确认/], [429, /冷却/], [409, /核对轮询/]]) {
    const p = await keyPage();
    p.server.save = () => { throw {statusCode: code, message: "private-url"}; };
    p.server.poll = () => pollReport({in_progress: true, last: pollRound({source: "startup"})});
    await p.get("poll-run").onclick();
    assert.match(p.get("poll-notice").textContent, hint);
    assert.match(p.get("poll-notice").textContent, /进行中/);
    assert.match(p.get("poll-last").textContent, /启动初始化/);
    assert.equal(p.get("poll-run").disabled, true);
    await p.get("poll-run").onclick();
    p.tick(90);
    assert.deepEqual(p.reads, [keyPath, pollPath, pollPath, keyPath]);
    assert.equal(p.posts.length, 1);
    assert.doesNotMatch(p.get("poll-notice").textContent, /private/);
  }
});

test("poll panel: untrusted replies and failed readback clear stale data and require a fresh read", async () => {
  const p = await keyPage();
  const run = p.get("poll-run"), read = () => p.get("poll-read").onclick();
  p.server.save = () => ({ok: true, result: pollRound({source: "private-url"}), wait_seconds: 0});
  p.server.poll = () => { throw new Error("private-error"); };
  await run.onclick();
  assert.match(p.get("poll-notice").textContent, /结果未确认.*读取轮询记录失败/);
  assert.equal(run.disabled, true);
  for (const bad of [{last: pollRound({reasons: ["private-key"]})}, {last: pollRound({source: "__proto__"})},
                     {wait_seconds: -1}, {next_poll_at: "private-time"}, {in_progress: 1}]) {
    p.server.poll = () => pollReport(bad);
    await read();
    assert.equal(run.disabled, true);
    assert.equal(p.get("poll-result").textContent, "—");
    assert.doesNotMatch(p.get("poll-notice").textContent + p.get("poll-reasons").textContent, /private/);
    await run.onclick();
  }
  assert.equal(p.posts.length, 1);
  p.server.poll = () => pollReport();
  await read();
  assert.equal(run.disabled, false);
  p.server.save = () => ({status: 403, error: "private-key"});
  const count = p.reads.length;
  await run.onclick();
  assert.equal(p.reads.length, count);
  assert.match(p.get("poll-notice").textContent, /登录/);
  assert.equal(run.disabled, true);
});

test("poll panel: no targets, unavailable keys and active probes block manual queries", async () => {
  const p = await keyPage(keyReport(), pollReport({next_poll_at: null}));
  const run = p.get("poll-run");
  assert.match(p.get("poll-next").textContent, /暂无/);
  assert.equal(run.disabled, true);
  p.server.poll = () => pollReport();
  for (const state of [{keys: []}, {probe_enabled: false}, {probe_busy: true},
                       {keys: [keyRow(1, {cooldown_seconds: 15, health: "cooling"})]}]) {
    p.server.report = () => keyReport(state);
    await p.get("poll-read").onclick();
    assert.equal(run.disabled, true);
    await run.onclick();
  }
  p.tick(15);
  assert.equal(run.disabled, false);
  assert.deepEqual(p.posts, []);
});

test("poll panel: reopening mid-request waits for one POST and preserves the entire group draft", async () => {
  const p = await page();
  editMixed(p);
  const before = p.draft();
  p.server.report = () => keyReport();
  const switching = p.ui.navigateTo("test");
  p.decide(true);
  await switching;
  let finish;
  p.server.save = () => new Promise(resolve => { finish = resolve; });
  const old = p.get("poll-run"), pending = old.onclick();
  await p.ui.navigateTo("groups");
  assert.deepEqual(p.draft(), before);
  const reopened = p.ui.navigateTo("test");
  p.decide(true);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(p.get("poll-run").disabled, true);
  await p.get("poll-run").onclick();
  const result = pollRound();
  p.server.poll = () => pollReport({last: result});
  finish({ok: true, result, wait_seconds: 0});
  await Promise.all([pending, reopened]);
  await old.onclick();
  assert.match(p.get("poll-result").textContent, /成功/);
  assert.doesNotMatch(p.get("poll-notice").textContent, /本次手动刷新/);
  assert.equal(p.reads.filter(path => path === pollPath).length, 2);
  assert.deepEqual(p.posts, [{endpoint: "poll/refresh", payload: {}}]);
  await p.ui.navigateTo("groups");
  assert.deepEqual(p.draft(), before);
  assert.equal(p.unload(), true);
});

test("key panel: initial read and countdown are passive, only approved fields reach the DOM", async () => {
  const p = await keyPage(keyReport({keys: [
    keyRow(1, {health: "cooling", requests: 9, successes: 6, failures: 2, cancelled: 1,
      consecutive_failures: 2, rate_limits: 1, cooldown_seconds: 8, probe_wait_seconds: 12,
      last_error: "rate_limited", key: "private-key", url: "private-url"}),
    keyRow(2, {health: "healthy", requests: 1, successes: 1}),
  ]}));
  const [title, health, stats, button] = p.keyRows()[0].children;
  assert.equal(title.textContent, "Key #1");
  assert.equal(health.textContent, "冷却中 · 8 秒");
  assert.match(stats.textContent, /请求 9 · 成功 6 · 失败 2 · 限流 1 · 在途 0 · 取消 1 · 连续失败 2 · 请求受限/);
  assert.equal(p.keyRows()[1].children[1].textContent, "正常");
  assert.doesNotMatch(JSON.stringify(p.keyRows()) + p.notice(), /private|a{24}/);
  assert.equal(button.disabled, true);
  await button.onclick();
  assert.equal(p.tick(8), 1);
  assert.equal(health.textContent, "待恢复");
  assert.equal(button.textContent, "4 秒后可检测");
  assert.equal(p.tick(4), 0);
  assert.equal(button.disabled, false);
  assert.deepEqual(p.reads, [keyPath, pollPath]);
  assert.deepEqual(p.posts, []);
});

test("key panel: one pinned request locks refresh, other keys and both combined controls", async () => {
  const p = await keyPage();
  let finish;
  p.server.save = () => new Promise(resolve => { finish = resolve; });
  const second = p.probe(1);
  const pending = second.onclick();
  for (const el of [second, p.probe(0), p.get("key-refresh"), p.get("test-steam-start")]) {
    assert.equal(el.disabled, true);
    await el.onclick();
  }
  assert.deepEqual(p.posts, [{endpoint: keyPath, payload: {number: 2, revision: keyRevision}}]);
  finish(keyReport({ok: false, result: "auth", number: 2, message: "private-key",
    keys: [keyRow(1, {probe_wait_seconds: 5}), keyRow(2, {health: "cooling", last_error: "auth",
      failures: 1, requests: 1, cooldown_seconds: 300, probe_wait_seconds: 300})]}));
  await pending;
  assert.match(p.notice(), /Key #2：鉴权失败/);
  assert.doesNotMatch(p.notice(), /private/);
  assert.equal(p.probe(1).disabled, true);
  assert.equal(p.get("key-refresh").disabled, false);
  assert.deepEqual(p.reads, [keyPath, pollPath]);
});

test("key panel: stale configuration refreshes once and only a new click may submit the new revision", async () => {
  const p = await keyPage();
  const stale = p.probe(0), revision = "b".repeat(24);
  p.server.report = () => keyReport({revision, keys: [keyRow(1)]});
  p.server.save = () => { throw {statusCode: 409, message: "private-key"}; };
  await stale.onclick();
  assert.match(p.notice(), /配置已变化/);
  assert.doesNotMatch(p.notice(), /private/);
  assert.equal(p.keyRows().length, 1);
  await stale.onclick();
  assert.equal(p.posts.length, 1);
  p.server.save = () => keyReport({revision, number: 1, ok: true, result: "ok",
    keys: [keyRow(1, {health: "healthy", requests: 1, successes: 1, probe_wait_seconds: 60})]});
  await p.probe(0).onclick();
  assert.match(p.notice(), /检测成功/);
  assert.deepEqual(p.posts.map(r => r.payload.revision), [keyRevision, revision]);
  assert.deepEqual(p.reads, [keyPath, pollPath, keyPath]);
});

test("key panel: ambiguous writes only read back; malformed or denied replies never expose errors", async () => {
  const p = await keyPage();
  p.server.save = () => { throw new Error("private-url"); };
  await p.probe(0).onclick();
  assert.match(p.notice(), /结果未确认/);
  assert.doesNotMatch(p.notice(), /private/);
  assert.equal(p.posts.length, 1);
  assert.deepEqual(p.reads, [keyPath, pollPath, keyPath]);
  p.server.save = () => ({status: 401, error: "private-key"});
  await p.probe(0).onclick();
  assert.match(p.notice(), /登录/);
  assert.equal(p.keyRows().length, 0);
  assert.equal(p.reads.length, 3);
  for (const bad of [{last_error: "private-key"}, {health: "__proto__"}, {requests: -1}, {number: 2}]) {
    p.server.report = () => keyReport({keys: [keyRow(1, bad)]});
    await p.reloadKeys();
    assert.equal(p.keyRows().length, 0);
    assert.match(p.notice(), /读取状态失败/);
    assert.doesNotMatch(p.notice(), /private/);
  }
  assert.equal(p.posts.length, 2);
});

test("key panel: disabled, busy, in-flight, throttled and empty states prevent probes", async () => {
  const p = await keyPage(keyReport({probe_enabled: false}));
  assert.match(p.notice(), /停用/);
  await p.probe(0).onclick();
  p.server.report = () => keyReport({probe_busy: true});
  await p.reloadKeys();
  assert.match(p.notice(), /进行中/);
  await p.probe(0).onclick();
  await p.combined();
  p.server.report = () => keyReport({keys: [keyRow(1, {requests: 1, in_flight: 1}), keyRow(2)]});
  await p.reloadKeys();
  await p.probe(0).onclick();
  assert.equal(p.posts.length, 0);
  p.server.save = () => { throw {status: 429, message: "private"}; };
  p.server.report = () => keyReport({keys: [keyRow(1), keyRow(2, {probe_wait_seconds: 5})]});
  await p.probe(1).onclick();
  assert.match(p.notice(), /检测间隔/);
  assert.equal(p.probe(1).disabled, true);
  p.server.report = () => keyReport({keys: []});
  await p.reloadKeys();
  assert.match(p.notice(), /尚未配置/);
  assert.equal(p.keyRows().length, 0);
  assert.equal(p.posts.length, 1);
  assert.deepEqual(p.reads.filter(path => path !== keyPath), [pollPath]);
});

test("key panel: combined test shares the lock, redacts diagnostics and reads updated counters", async () => {
  const p = await keyPage();
  let finish;
  p.server.combined = () => new Promise(resolve => { finish = resolve; });
  const pending = p.combined();
  await p.combined();
  await p.probe(0).onclick();
  p.server.report = () => keyReport({keys: [keyRow(1, {requests: 1, successes: 1, probe_wait_seconds: 60})]});
  finish({steam_api: "ok", steam_store: "http_503", sgdb: "private-key", cover_horizontal: "not_found"});
  await pending;
  assert.match(p.get("test-steam-result").innerHTML, /正常.*http_503/);
  assert.doesNotMatch(p.get("test-sgdb-result").innerHTML, /private/);
  assert.equal(p.probe(0).disabled, true);
  assert.deepEqual(p.reads, [keyPath, pollPath, "test/steam", keyPath]);
  assert.deepEqual(p.posts, []);
});

test("key panel: remount waits for an in-flight probe, discards the old result and stops detached timers", async () => {
  const p = await keyPage();
  let finish;
  p.server.save = () => new Promise(resolve => { finish = resolve; });
  const pending = p.probe(0).onclick();
  const reopened = p.ui.renderTest();
  assert.equal(p.get("key-refresh").disabled, true);
  assert.equal(p.reads.length, 2);
  p.server.report = () => keyReport({keys: [keyRow(1, {probe_wait_seconds: 8})]});
  finish(keyReport({ok: true, result: "ok", number: 1}));
  await Promise.all([pending, reopened]);
  assert.equal(p.keyRows().length, 1);
  assert.doesNotMatch(p.notice(), /检测成功/);
  assert.deepEqual(p.reads, [keyPath, pollPath, keyPath, pollPath]);
  assert.equal(p.posts.length, 1);
  p.get("content").innerHTML = "";
  assert.equal(p.tick(1), 0);
});

test("G7: mapping can only be staged in group management, not through general settings", async () => {
  const p = await page();
  assert.ok(!p.reads.includes("settings"));
  const mapping = await p.openMapping();
  editMixed(p);
  const before = p.draft();
  p.input("cfg-mapping", x + "|123");
  p.get("mapping-stage").onclick();
  assert.match(p.errors.pop(), /现有草稿/);
  assert.equal(mapping.value, x + "|123");
  assert.deepEqual(p.posts, []);
  const leaving = p.ui.navigateTo("settings");
  p.decide(true);
  await leaving;
  assert.equal(p.get("cfg-mapping"), undefined);
  p.fillNumbers();
  await p.ui.saveSet();
  assert.equal(p.posts.length, 1);
  assert.equal(p.posts[0].endpoint, "settings/update");
  assert.ok(!("steam_group_mapping" in p.posts[0].payload));
  await p.ui.navigateTo("groups");
  assert.equal(p.get("cfg-mapping").value, x + "|123");
  assert.deepEqual(p.draft(), before);
});

test("G8: general settings never render or post the daily schedule, even from a stale view", async () => {
  const p = await page();
  p.server.settings = {rank_push_hour: 8, rank_push_minute: 30, fixed_poll_interval: 120};
  await p.ui.navigateTo("settings");
  for (const id of ["cfg-rank_push_hour", "cfg-rank_push_minute", "push-hour", "push-min"]) {
    assert.equal(p.get(id), undefined);
  }
  p.fillNumbers();
  p.get("cfg-fixed_poll_interval").value = "600";
  // A command updated the schedule while the settings form was open.
  p.server.settings = {...p.server.settings, rank_push_hour: 21, rank_push_minute: 45};
  p.server.save = () => {
    Object.assign(p.server.settings, p.posts.at(-1).payload);
    return {ok: true};
  };
  await p.ui.saveSet();
  assert.equal(p.posts.length, 1);
  const [{endpoint, payload}] = p.posts;
  assert.equal(endpoint, "settings/update");
  assert.equal(payload.fixed_poll_interval, 600);
  assert.ok(!("rank_push_hour" in payload || "rank_push_minute" in payload));
  assert.equal(p.server.settings.rank_push_hour, 21);
  assert.equal(p.server.settings.rank_push_minute, 45);
  assert.deepEqual(p.errors, []);
});

test("G8: daily push rejects invalid, empty and fractional fields without a request", async () => {
  const p = await page();
  p.server.push = {rank_push_hour: 8, rank_push_minute: 30};
  await p.ui.navigateTo("push");
  for (const [h, m] of [[25, 60], [24, 0], [0, 60], [-1, 0], [8, -1], [1.5, 30], [8, 0.5], ["", 30], [8, ""]]) {
    p.get("push-hour").value = String(h);
    p.get("push-min").value = String(m);
    await p.ui.updPush();
    assert.match(p.errors.pop(), /0–23.*0–59/);
  }
  assert.deepEqual(p.posts, []);
});

test("G8: daily push accepts both boundaries and reads the saved pair after reopening", async () => {
  const p = await page();
  p.server.push = {rank_push_hour: 8, rank_push_minute: 30, rank_push_all: true,
    rank_push_groups: ["A"], all_groups: ["A", "B"]};
  p.server.save = () => {
    Object.assign(p.server.push, p.posts.at(-1).payload);
    return {ok: true, ...p.server.push};
  };
  await p.ui.navigateTo("push");
  for (const [h, m] of [[0, 0], [23, 59]]) {
    p.get("push-hour").value = String(h);
    p.get("push-min").value = String(m);
    await p.ui.updPush();
    assert.deepEqual(p.posts.at(-1), {endpoint: "push/update", payload: {rank_push_hour: h, rank_push_minute: m}});
    await p.ui.navigateTo("test");
    await p.ui.navigateTo("push");
    assert.equal(p.get("push-hour").valueAsNumber, h);
    assert.equal(p.get("push-min").valueAsNumber, m);
    await p.ui.updPush(); // no changes
  }
  assert.equal(p.posts.length, 2);
  assert.ok(p.get("push-rank-scope"));
  assert.match(p.get("push-group-list").innerHTML, /checked.*群A.*群B/);
  assert.deepEqual(p.errors, []);
});

test("G8: daily push only patches changed fields and keeps edits made during a save", async () => {
  const p = await page();
  p.server.push = {rank_push_hour: 8, rank_push_minute: 30};
  await p.ui.navigateTo("push");
  let finish;
  p.server.save = () => new Promise(resolve => { finish = resolve; });
  p.get("push-hour").value = "21";
  const saving = p.ui.updPush();
  await p.ui.updPush();
  p.get("push-hour").value = "22";
  finish({ok: true, rank_push_hour: 21, rank_push_minute: 45});
  await saving;
  assert.deepEqual(p.posts, [{endpoint: "push/update", payload: {rank_push_hour: 21}}]);
  assert.equal(p.get("push-hour").valueAsNumber, 22);
  assert.equal(p.get("push-min").valueAsNumber, 45);
  p.get("push-hour").value = "21";
  p.get("push-min").value = "15";
  p.server.save = () => ({ok: false, error: "配置保存失败"});
  await p.ui.updPush();
  assert.deepEqual(p.posts[1], {endpoint: "push/update", payload: {rank_push_minute: 15}});
  assert.match(p.errors.pop(), /保存失败/);
  assert.equal(p.get("push-min").valueAsNumber, 15);
  p.get("push-min").value = "45";
  await p.ui.updPush();
  assert.equal(p.posts.length, 2);
});

test("G8: mapping read failure is not an empty list; reload and navigation protect unsaved input", async () => {
  const p = await page();
  p.server.settingsError = "读取超时";
  const field = await p.openMapping();
  assert.equal(field.disabled, true);
  assert.match(p.get("mapping-status").textContent, /读取超时/);
  p.get("mapping-stage").onclick();
  assert.equal(p.get("draft-submit").disabled, true);
  p.server.settingsError = "";
  p.server.settings = {steam_group_mapping: "unexpected"};
  await p.get("mapping-reload").onclick();
  assert.equal(field.disabled, true);
  p.server.settings = {steam_group_mapping: [x + "|123"]};
  await p.get("mapping-reload").onclick();
  assert.equal(field.value, x + "|123");
  assert.equal(p.unload(), false);
  p.get("mapping-stage").onclick();
  assert.match(p.get("mapping-status").textContent, /没有变更/);
  p.input("cfg-mapping", "");
  assert.equal(p.unload(), true);
  const reload = p.get("mapping-reload").onclick();
  p.decide(false);
  await reload;
  assert.equal(field.value, "");
  const leaving = p.ui.navigateTo("test");
  p.decide(true);
  await leaving;
  assert.equal(p.unload(), true);
  await p.ui.navigateTo("groups");
  assert.equal(p.get("advanced-import").open, true);
  assert.equal(p.get("cfg-mapping").value, "");
  const reset = p.get("mapping-reload").onclick();
  p.decide(true);
  await reset;
  assert.equal(p.get("cfg-mapping").value, x + "|123");
  assert.equal(p.unload(), false);
  assert.deepEqual(p.posts, []);
});

test("G8: mapping uses the common review, pins original rows and saves just the list once", async () => {
  const p = await page();
  const existing = " " + x + "|123 ", added = y + "|bot:GroupMessage:0_456";
  p.server.settings = {steam_group_mapping: [existing], retry_times: 7};
  const field = await p.openMapping();
  assert.equal(field.value, existing);
  p.input("cfg-mapping", existing + "\n\n" + added + "\n" + added);
  p.get("mapping-stage").onclick();
  assert.match(p.get("draft-count").textContent, /高级导入/);
  assert.match(p.get("draft-items").children[0].textContent, /增量导入[\s\S]*新增 1 行/);
  p.ui.stageGroupRemoval("B", x);
  assert.match(p.errors.pop(), /独立批次/);
  await p.confirm("draft-submit", false);
  assert.equal(p.posts.length, 0);
  assert.equal(p.get("draft-submit").disabled, false);
  assert.equal(p.get("advanced-import").inert, true);
  const submit = p.get("draft-submit").onclick;
  p.server.save = () => {
    p.server.settings.steam_group_mapping = [existing, added];
    return {ok: true, warning: "配置已保存，部分映射未导入"};
  };
  const saving = submit();
  p.decide(true);
  await submit();
  await saving;
  assert.deepEqual(p.posts, [{endpoint: "settings/update", payload: {steam_group_mapping: [existing, added]}}]);
  assert.equal(p.reads.filter(r => r === "groups").length, 2);
  assert.equal(p.reads.filter(r => r === "bindings").length, 2);
  assert.equal(p.reads.filter(r => r === "settings/mapping").length, 3);
  assert.equal(field.value, existing + "\n" + added);
  assert.match(p.get("quick-result").textContent, /部分映射未导入/);
  assert.equal(p.unload(), false);
  assert.equal(p.get("draft-submit").disabled, true);
  assert.equal(p.get("advanced-import").inert, false);
});

test("G8: removing the last mapping edits the list, not a live monitor", async () => {
  const p = await page();
  p.server.settings.steam_group_mapping = [x + "|123"];
  await p.openMapping();
  p.input("cfg-mapping", "");
  p.get("mapping-stage").onclick();
  p.server.save = () => {
    p.server.settings.steam_group_mapping = [];
    return {ok: true};
  };
  await p.confirm();
  assert.match(p.dialogs[0], /不会停止监控[\s\S]*移出清单 1 行/);
  assert.deepEqual(p.posts, [{endpoint: "settings/update", payload: {steam_group_mapping: []}}]);
  assert.equal(p.get("cfg-mapping").value, "");
  assert.deepEqual(p.visible(), [x, y]);
  assert.equal(p.unload(), false);
});

test("G8: mapping rejects stale data after confirmation and never overwrites the other list", async () => {
  const p = await page();
  const field = await p.openMapping();
  p.input("cfg-mapping", x + "|123");
  p.get("mapping-stage").onclick();
  const done = p.get("draft-submit").onclick();
  p.server.settings.steam_group_mapping = [y + "|456"];
  p.decide(true);
  await done;
  assert.match(p.get("draft-status").textContent, /已变化.*未提交/);
  assert.deepEqual(p.posts, []);
  p.get("draft-undo").onclick();
  assert.equal(field.value, x + "|123");
  const reload = p.get("mapping-reload").onclick();
  p.decide(true);
  await reload;
  assert.equal(field.value, y + "|456");
});

test("G8: mapping save failure retains the batch and undo returns editable text", async () => {
  const p = await page();
  const field = await p.openMapping();
  p.input("cfg-mapping", x + "|123");
  p.get("mapping-stage").onclick();
  p.server.save = () => ({status: "error", message: "插件配置保存失败"});
  await p.confirm();
  assert.match(p.get("draft-status").textContent, /插件配置保存失败.*已保留草稿/);
  assert.equal(p.posts.length, 1);
  assert.equal(p.get("draft-submit").disabled, false);
  await p.confirm("draft-clear", false);
  assert.equal(p.get("advanced-import").inert, true);
  p.get("draft-undo").onclick();
  assert.equal(p.get("advanced-import").inert, false);
  assert.equal(field.value, x + "|123");
  assert.equal(p.unload(), true);
});

for (const lost of [false, true]) {
  test("G8: mapping recovery uses reads only after " + (lost ? "lost response" : "failed read-back"), async () => {
    const p = await page();
    const field = await p.openMapping();
    p.input("cfg-mapping", x + "|123");
    p.get("mapping-stage").onclick();
    p.server.save = () => {
      p.server.settings.steam_group_mapping = [x + "|123"];
      if (lost) throw new Error("连接中断");
      p.server.settingsError = "回读超时";
      return {ok: true};
    };
    await p.confirm();
    assert.match(p.get("draft-status").textContent, lost ? /结果未知/ : /已保存.*回读超时/);
    assert.match(p.get("draft-read").textContent, /映射和关系/);
    assert.equal(p.get("draft-submit").disabled, true);
    await p.get("draft-submit").onclick();
    p.server.settingsError = "";
    await p.get("draft-read").onclick();
    assert.equal(p.get("draft-submit").disabled, true);
    assert.equal(p.get("draft-read").hidden, true);
    assert.equal(field.value, x + "|123");
    assert.equal(p.posts.length, 1);
    assert.equal(p.unload(), false);
  });
}

test("G7: independent operations and navigation cannot replace the active draft confirmation", async () => {
  const p = await page();
  editMixed(p);
  const before = p.draft();
  const submitting = p.get("draft-submit").onclick();
  await p.ui.delGroup("A");
  await p.ui.navigateTo("test");
  assert.equal(p.dialogs.length, 1);
  assert.match(p.dialogs[0], /确认提交/);
  p.decide(false);
  await submitting;
  assert.deepEqual(p.draft(), before);
  assert.equal(p.unload(), true);
  assert.deepEqual(p.posts, []);
  await p.confirm();
  assert.equal(p.unload(), false);
  assert.equal(p.posts.length, 1);
});

test("G7: independent confirmation and in-flight request exclude concurrent edits until read-back", async () => {
  const p = await page();
  p.check(x);
  let finish;
  p.server.save = () => new Promise(resolve => { finish = resolve; });
  p.ui.delGroup("C");
  assert.deepEqual(p.posts, []);
  assert.deepEqual(p.dialogs, []);
  const pending = p.get("draft-submit").onclick();
  assert.match(p.dialogs[0], /整群删除.*[\s\S]*移除此群分发/);
  assert.equal(p.get("monitored-panel").inert, true);
  p.toggle(p.box("D"));
  assert.deepEqual(p.draft(), []);
  p.decide(true);
  await new Promise(resolve => setImmediate(resolve));
  await p.ui.delGroup("C");
  await p.ui.navigateTo("test");
  assert.equal(p.unload(), true);
  assert.equal(p.dialogs.length, 1);
  assert.deepEqual(p.posts, [{endpoint: "groups/delete-group", payload: {
    group_id: "C", snapshot: {[y]: {primary: "B", routes: ["C"]}},
  }}]);
  p.server.groups = {A: groups.A, B: groups.B};
  finish({ok: true});
  await pending;
  assert.equal(p.get("monitor-group-count").textContent, "2个监控群");
  assert.equal(p.get("monitored-panel").inert, false);
  assert.equal(p.unload(), false);
  p.toggle(p.box("D"));
  assert.equal(p.draft().length, 1);
});

test("G7: independent import cancellation and unknown responses retain text without replay", async () => {
  const p = await page();
  p.input("quick-group", "D");
  p.get("quick-ids").value = x;
  p.get("add-monitors").onclick();
  await p.confirm("draft-submit", false);
  assert.equal(p.get("quick-ids").value, x);
  assert.deepEqual(p.posts, []);
  p.server.save = () => { throw new Error("连接中断"); };
  await p.confirm();
  assert.match(p.get("draft-status").textContent, /结果未知/);
  assert.equal(p.get("quick-ids").value, x);
  await p.get("draft-submit").onclick();
  p.get("add-monitors").onclick();
  assert.match(p.errors.pop(), /重新读取关系/);
  await p.get("draft-read").onclick();
  assert.equal(p.dialogs.length, 2);
  assert.deepEqual(p.posts, [{endpoint: "groups/import-batch", payload: {group_ids: ["D"], text: x}}]);
});

test("G7: a populated binding modal guards reload and navigation until explicitly closed", async () => {
  const p = await page();
  p.ui.showBindModal(x);
  assert.equal(p.unload(), false);
  p.get("bind-nick").value = "account note";
  assert.equal(p.unload(), true);
  await p.ui.navigateTo("test");
  assert.match(p.errors.pop(), /关闭当前弹窗/);
  assert.equal(p.get("bind-nick").value, "account note");
  p.get("bind-modal").classList.remove("show");
  assert.equal(p.unload(), false);
  assert.deepEqual(p.posts, []);
});

test("G8: group detail prefills the one input and single removal merges into relationship edits", async () => {
  const p = await page();
  const detail = p.get("group-detail-header").innerHTML + p.get("group-detail-body").innerHTML;
  assert.match(detail, /prepareGroupInput/);
  assert.match(detail, /stageGroupRemoval/);
  assert.doesNotMatch(detail, /showAddSIDModal|showBatchModal|removeSteamID/);
  p.pick("B");
  await p.ui.prepareGroupInput("A");
  assert.equal(p.get("quick-group").value, "A");
  assert.ok(p.get("quick-input").open && p.get("manual-target").open);
  p.get("quick-ids").value = y;
  const change = p.ui.prepareGroupInput("B");
  p.decide(false);
  await change;
  assert.equal(p.get("quick-group").value, "A");
  assert.equal(p.get("quick-ids").value, y);
  p.check(x);
  p.toggle(p.box("D"));
  p.ui.stageGroupRemoval("B", x);
  p.ui.stageGroupRemoval("B", x);
  assert.deepEqual(p.draft()[0].removed, ["B"]);
  assert.deepEqual(p.posts, []);
  await p.confirm();
  assert.equal(p.posts.length, 1);
  assert.equal(p.posts[0].endpoint, "groups/change-batch");
  assert.deepEqual(p.posts[0].payload.per_player, {[x]: ["B"]});
  assert.deepEqual(p.posts[0].payload.additions.D.players, [x]);
  assert.equal(p.get("quick-ids").value, y);
});

test("first use: the next step and counts follow the same parser as staging",async()=>{
  const p=await page();
  assert.match(p.get("quick-target").textContent,/先勾选/);
  p.input("quick-ids",x+"，"+x+"; "+y);
  assert.match(p.get("quick-target").textContent,/2 项输入.*目标群/);
  p.pick("D");
  assert.match(p.get("quick-target").textContent,/群D.*2 项输入.*暂存添加/);
  p.select("quick-mode","lines");
  p.input("quick-ids","# comments\n \n  # row");
  assert.match(p.get("quick-target").textContent,/没有可用/);
  p.input("quick-ids","# skip\n"+x+" 10001 nickname");
  assert.match(p.get("quick-target").textContent,/1 行待导入/);
  assert.ok(p.get("delete-monitors").hidden);
  p.get("add-monitors").onclick();
  assert.equal(p.get("jump-draft").hidden,false);
  assert.match(p.get("draft-notice").textContent,/第 3 步/);
  p.get("draft-undo").onclick();
  assert.ok(p.get("jump-draft").hidden);
  p.input("quick-group","223344");
  assert.match(p.get("quick-target").textContent,/手动目标：223344.*1 行/);
  assert.equal(p.get("selected-groups").children.length,0);
  assert.deepEqual(p.posts,[]);
});

test("guidance: hidden selections and broad fill are explicit; reading routes is not an edit",async()=>{
  const p=await page();
  const a={sid:x,steam_name:"Alpha"}, b={sid:y,steam_name:"Beta"};
  p.server.groups={A:[a,b],...Object.fromEntries([..."BCDE"].map(id=>[id,[{...a,is_push_group:true}]]))};
  await p.render();
  const row=p.player(x), more=row.children.at(-1);
  assert.equal(more["aria-expanded"],"false");
  more.onclick();
  assert.equal(more["aria-expanded"],"true");
  assert.match(row.children[0].children[1].children[2].textContent,/B、C、D、E/);
  assert.equal(row.selectionBox.checked,false);
  p.check(y);
  p.input("monitor-search","Alpha");
  assert.equal(p.get("hidden-selection").hidden,false);
  assert.equal(p.get("stop-impact").hidden,false);
  assert.match(p.get("route-impact").textContent,/全部可选群.*4 条/);
  p.input("route-search","D");
  assert.match(p.get("route-impact").textContent,/匹配页.*1 条/);
  p.input("monitor-search","");
  assert.ok(p.get("hidden-selection").hidden);
  assert.deepEqual(p.draft(),[]);
  assert.deepEqual(p.posts,[]);
});

test("directory: active or new first, natural ID and name, exact search and pinned click order", async () => {
  const p=await page();
  const named=(id,name)=>({...group(id),name});
  p.server.groups={"20":[{sid:x,steam_name:"Team10"}],"9":[{sid:y,steam_name:"Team2"}],"4":[]};
  p.server.directory=[named("20","Team10"),named("9","Team2"),named("2","Team1"),
    named("4","Team3"),{...named("1","Team0"),conflict:true}];
  await p.render();
  const list=()=>p.get("joined-groups").children.map(row=>row.children[0].value.split("_").at(-1));
  const before=p.reads.slice();
  assert.deepEqual(list(),["9","20","2","4","1"]);
  assert.deepEqual(p.visible(),[y,x]);
  p.pick("20");
  p.select("group-sort","new");
  assert.deepEqual(list(),["2","4","9","20","1"]);
  p.pick("2");
  p.select("group-sort","name");
  assert.deepEqual(list(),["2","9","4","20","1"]);
  p.select("group-sort","id");
  assert.deepEqual(list(),["2","4","9","20","1"]);
  p.select("group-sort","active");
  p.input("group-search","2");
  assert.deepEqual(list(),["2","9","20"]);
  assert.match(p.get("quick-target").textContent,/Team10.*2 个群/);
  p.input("quick-ids",x);
  p.get("add-monitors").onclick();
  assert.match(p.get("draft-items").children[0].textContent,/Team10.*0_20.*Team1.*0_2/);
  assert.equal(p.get("draft-clear").hidden,true);
  p.get("draft-undo").onclick();
  assert.equal(p.get("quick-ids").value,x);
  assert.equal(p.get("group-filters").inert,false);
  assert.deepEqual(p.reads,before);
  assert.deepEqual(p.posts,[]);
});

test("exact player nickname and group ID outrank partial matches without clearing selections", async () => {
  const p=await page();
  p.server.groups={A:[{sid:x,steam_name:"A-Beta"}],B:[{sid:y,steam_name:"Beta"}]};
  p.server.directory=[group("A"),group("B"),{...group("C"),name:"A2"}];
  await p.render();
  p.check(x);
  p.input("monitor-search","beta");
  assert.deepEqual(p.visible(),[y,x]);
  assert.equal(p.player(x).selectionBox.checked,true);
  p.input("route-search","A");
  assert.equal(p.get("route-list").children[0],p.route("A"));
  p.input("route-search","");
  p.pick("B");
  p.check(y);
  assert.equal(p.get("route-list").children[0],p.route("B"));
  assert.deepEqual(p.posts,[]);
});

test("G8: staged multi-group import pins order, de-duplicates and sends one confirmed write", async () => {
  const p = await page();
  p.pick("E");
  p.pick("D");
  p.get("quick-ids").value = x + "，" + y + "; " + x + "\n" + y;
  p.get("add-monitors").onclick();
  assert.match(p.get("draft-count").textContent, /添加监控.*1 批/);
  assert.match(p.get("draft-items").children[0].textContent, /群E（bot:GroupMessage:0_E）、群D（bot:GroupMessage:0_D）[\s\S]*玩家 2/);
  p.get("clear-groups").onclick();
  p.pick("C");
  p.ui.stageGroupRemoval("B", x);
  assert.match(p.errors.pop(), /独立批次/);
  await p.ui.unbindQQ(x, "account");
  assert.match(p.errors.pop(), /现有草稿/);
  assert.deepEqual(p.posts, []);
  let finish;
  p.server.save = () => new Promise(resolve => { finish = resolve; });
  const submit = p.get("draft-submit").onclick;
  const done = submit();
  await submit();
  assert.equal(p.dialogs.length, 1);
  p.decide(true);
  await new Promise(resolve => setImmediate(resolve));
  await submit();
  assert.deepEqual(p.posts, [{endpoint: "groups/import-batch", payload: {
    group_ids: [group("E").session, group("D").session], text: x + "\n" + y,
  }}]);
  finish({ok: true, imported: 3, primary: 1, push: 2, skipped: 1, errors: []});
  await done;
  assert.equal(p.get("quick-ids").value, "");
  assert.equal(p.get("draft-submit").disabled, true);
  assert.equal(p.unload(), false);
});

test("G8: manual session and original binding rows survive navigation, partial success is not replayed", async () => {
  const p = await page();
  const session = "custom:GroupMessage:42_external";
  const text = "# example\n" + x + " openid first player\n\nbad";
  p.input("quick-group", session);
  p.select("quick-mode", "lines");
  assert.ok(p.get("delete-monitors").hidden);
  p.get("quick-ids").value = text;
  p.get("add-monitors").onclick();
  const leaving = p.ui.navigateTo("test");
  p.decide(true);
  await leaving;
  await p.ui.navigateTo("groups");
  assert.equal(p.get("quick-mode").value, "lines");
  assert.equal(p.get("quick-ids").value, text);
  assert.equal(p.unload(), true);
  p.server.save = () => ({
    ok: true, imported: 1, primary: 1, push: 0, skipped: 0,
    groups: {external: {primary: 1, push: 0, skipped: 0}},
    inactive: ["external"], errors: ["第4行: 无效SteamID - bad"],
  });
  await p.confirm();
  assert.match(p.dialogs.at(-1), /逐行导入[\s\S]*openid first player/);
  assert.match(p.get("quick-result").textContent, /群 external：主监控 \+1[\s\S]*未启动[\s\S]*部分成功[\s\S]*第4行/);
  assert.equal(p.get("quick-ids").value, "");
  await p.get("draft-submit").onclick();
  assert.deepEqual(p.posts, [{endpoint: "groups/import-batch", payload: {group_ids: [session], text}}]);
});

test("G8: total row failure retains input for correction and explicit rejection preserves the batch", async () => {
  const p = await page();
  p.input("quick-group", "A");
  p.get("quick-ids").value = "bad";
  p.get("add-monitors").onclick();
  p.server.save = () => ({ok: true, imported: 0, primary: 0, push: 0, skipped: 0, errors: ["第1行: 无效"]});
  await p.confirm();
  assert.match(p.get("quick-result").textContent, /第1行/);
  assert.match(p.get("draft-status").textContent, /保留草稿/);
  p.get("draft-undo").onclick();
  assert.equal(p.get("quick-input").inert, false);
  assert.equal(p.get("quick-ids").value, "bad");
  p.get("quick-ids").value = x;
  p.get("add-monitors").onclick();
  p.server.save = () => ({ok: false, error: "保存失败"});
  await p.confirm();
  assert.match(p.get("draft-status").textContent, /保存失败.*保留草稿/);
  await p.confirm("draft-clear", false);
  assert.equal(p.get("draft-submit").disabled, false);
  await p.confirm("draft-clear");
  assert.equal(p.get("draft-submit").disabled, true);
  assert.equal(p.get("quick-ids").value, x);
  assert.equal(p.posts.length, 2);
});

test("G8: session changes during confirmation block staged input deletion", async () => {
  const p = await page();
  p.pick("A");
  p.get("quick-ids").value = x + " " + x;
  p.get("delete-monitors").onclick();
  const submit = p.get("draft-submit").onclick();
  assert.match(p.dialogs[0], /按输入移除[\s\S]*清理对应绑定/);
  p.server.directory = [{...group("A"), session: "other:GroupMessage:0_A"}];
  await p.refresh();
  p.decide(true);
  await submit;
  assert.deepEqual(p.posts, []);
  assert.match(p.get("draft-status").textContent, /会话已变化/);
  await p.get("draft-read").onclick();
  p.get("draft-undo").onclick();
  p.input("quick-group", "A");
  p.get("delete-monitors").onclick();
  p.server.save = () => ({ok: true, removed: 1, skipped: 0,
    groups: {A: {removed: 1, skipped: 0}}, promoted: {[x]: "B"}});
  await p.confirm();
  assert.deepEqual(p.posts, [{endpoint: "groups/delete-batch", payload: {group_ids: ["A"], steamids: [x]}}]);
  assert.match(p.get("quick-result").textContent, /群 A：删除 1[\s\S]*新主监控群 B/);
});

test("G8: whole-group scope is reviewed, cancellable and invalidated by added members", async () => {
  const p = await page();
  p.ui.delGroup("B");
  assert.equal(p.unload(), true);
  assert.match(p.get("draft-items").children[0].textContent, /影响 2.*[\s\S]*移除此群分发[\s\S]*自动晋升/);
  await p.confirm("draft-submit", false);
  assert.equal(p.get("draft-submit").disabled, false);
  p.server.groups = {...groups, B: [...groups.B, {sid: "new"}]};
  await p.render();
  await p.get("draft-submit").onclick();
  assert.match(p.get("draft-status").textContent, /监控关系已变化/);
  assert.equal(p.dialogs.length, 1);
  assert.deepEqual(p.posts, []);
  await p.get("draft-read").onclick();
  p.get("draft-undo").onclick();
  assert.equal(p.unload(), false);
});

test("G7: binding modal and note changes work after explicitly clearing a draft", async () => {
  const p = await page();
  editMixed(p);
  await p.confirm("draft-clear");
  p.ui.showBindModal(x);
  p.get("bind-qq").value = "account";
  await p.get("bind-confirm").onclick();
  assert.equal(p.get("bind-modal").classList.contains("show"), false);
  const editing = p.ui.editBindNick(x, "account", "");
  p.get("page-dialog-input").value = "new note";
  p.decide(true);
  await editing;
  const cancel = p.ui.unbindQQ(x, "account");
  p.decide(false);
  await cancel;
  assert.deepEqual(p.posts, [
    {endpoint: "bindings/add", payload: {steamid: x, qq: "account", nickname: ""}},
    {endpoint: "bindings/update", payload: {qq: "account", nickname: "new note"}},
  ]);
  assert.deepEqual(p.errors, []);
});


test("maintenance preview uses the existing draft confirmation and consumes one ticket", async()=>{
  const p=await page();
  p.server.save=()=>p.posts.length===1?{token:"ticket",lines:["duplicate A"]}:{ok:true,count:1};
  await p.get("repair-plan").onclick();
  assert.deepEqual(p.posts,[{endpoint:"groups/maintenance",payload:{kind:"repair"}}]);
  assert.match(restoreLines(p),/duplicate A/);
  await p.confirm();
  assert.deepEqual(p.posts[1].payload,{kind:"repair",token:"ticket",confirmed:true});
  assert.equal(p.unload(),false);
});

test("1000 players: bounded rows, cross-page selection, search and full selection",async()=>{
  const p=await page();
  p.server.groups={A:Array.from({length:1000},(_,i)=>({sid:String(BigInt(x)+BigInt(i)),steam_name:"Name-"+i}))};
  await p.render();
  assert.equal(p.visible().length,150);
  p.check(x);
  p.get("monitor-next").onclick();
  assert.ok(!p.player(x));
  p.check(p.visible()[1]);
  p.get("monitor-prev").onclick();
  assert.ok(p.player(x).selectionBox.checked);
  p.get("check-players").onclick();
  assert.match(p.get("player-count").textContent,/已选 1000/);
  p.input("monitor-search","Name-999");
  assert.equal(p.visible().length,1);
  assert.match(p.get("player-count").textContent,/隐藏 999/);
  assert.equal(p.posts.length,0);
});

test("rank settings search and remove orphan subscriptions in one verified write",async()=>{
  const p=await page();
  p.server.push={rank_push_hour:8,rank_push_minute:30,rank_push_all:false,rank_push_groups:["A","B","C"],all_groups:["A","B","C"],orphan_groups:["C"]};
  p.server.readDirectory=()=>({group_names:{A:"One",B:"Two",C:"Two more"}});
  await p.ui.navigateTo("push");
  p.input("push-search","Two");
  assert.match(p.get("push-group-list").innerHTML,/仅剩订阅/);
  p.server.save=()=>{p.server.push.rank_push_groups=["A"];return {ok:true}};
  await p.confirm("push-disable");
  assert.equal(p.posts.length,0);
  await p.ui.updPush();
  assert.deepEqual(p.posts,[{endpoint:"push/groups/remove",payload:{group_ids:["B","C"]}}]);
  assert.deepEqual(p.errors,[]);
});

test("batch probes reuse single-key endpoint and skip cooling keys",async()=>{
  const report=keyReport({keys:[keyRow(1),keyRow(2,{cooldown_seconds:40,health:"cooling"})]});
  const p=await keyPage(report);
  p.server.save=()=>({...report,ok:true,result:"ok",number:1});
  await p.get("key-batch").onclick();
  assert.deepEqual(p.posts,[{endpoint:"test/steam/keys",payload:{number:1,revision:keyRevision}}]);
});


test("paged group/route search retains selection and candidate index across pages", async () => {
  const p = await page();
  const ids = Array.from({length: 301}, (_, i) => String(10000 + i));
  p.server.directory = ids.map(group);
  p.server.groups = {[ids[0]]: [{sid: x, steam_name: "Player"}]};
  await p.render();
  p.get("joined-next").onclick();
  assert.equal(p.get("joined-groups").children.length, 150);
  p.get("joined-next").onclick();
  assert.equal(p.get("joined-groups").children.length, 1);
  let builds = 0;
  const index = p.ui.indexCandidates;
  p.ui.indexCandidates = (...args) => { builds++; return index(...args); };
  p.get("check-players").onclick();
  assert.equal(builds, 1);
  p.get("routes-next").onclick();
  p.get("routes-next").onclick();
  assert.equal(p.get("route-list").children.length, 1);
  p.input("route-search", ids[0]);
  assert.equal(builds, 1);
  assert.ok(p.box(ids[0]).disabled);
  p.input("route-search", ids[300]);
  assert.ok(!p.box(ids[300]).disabled);
  assert.deepEqual(p.posts, []);
});

test("compact snapshots share repeated profiles without merging primary and push",async()=>{
  const p=await page();
  const wire={format:"groups-v1",players:{[x]:{sid:x,name:"A"}},groups:{
    A:[[x,false]],B:[[x,true]],C:[[x,true]],D:[],
  }};
  const rows=p.ui.expandGroupSnapshot(wire);
  assert.equal(rows.B[0],rows.C[0]);
  assert.equal(rows.A[0].is_push_group,false);
  assert.equal(rows.B[0].is_push_group,true);
  assert.equal(rows.D.length,0);
  assert.throws(()=>p.ui.expandGroupSnapshot({...wire,players:{}}),/不完整/);
  assert.equal(p.ui.expandGroupSnapshot({groups}),groups);
});

test("maintenance verification never replays the confirmation ticket",async()=>{
  const p=await page();
  p.server.save=()=>({matches:false});
  assert.equal(await p.ui.verifyMaintenance({kind:"settings",raw:"data",confirmed:true,token:"old"}),false);
  assert.deepEqual(p.posts,[{endpoint:"groups/maintenance",payload:{kind:"settings",raw:"data",verify_only:true}}]);
  p.server.save=()=>({ok:true});
  await assert.rejects(p.ui.verifyMaintenance({kind:"repair"}),/未确认/);
  assert.match(p.ui.batchResult({kind:"maintenance",label:"修复"},{count:1,
    protection:".before-repair-"+"a".repeat(32)+".json"}),/原始副本/);
});

test("paged subscriptions select every matching page",async()=>{
  const p=await page(),all=Array.from({length:301},(_,i)=>String(1000+i));
  p.server.push={rank_push_hour:8,rank_push_minute:30,rank_push_all:false,rank_push_groups:[],all_groups:all};
  await p.ui.navigateTo("push");
  assert.equal(p.get("push-group-list").innerHTML.match(/checkbox/g).length,150);
  p.get("push-next").onclick();
  assert.match(p.get("push-page").textContent,/2 \/ 3/);
  p.input("push-search","1");
  assert.match(p.get("push-page").textContent,/1 \/ 3/);
  p.server.save=()=>{p.server.push.rank_push_groups=all;return {ok:true}};
  await p.confirm("push-enable");
  assert.equal(p.posts.length,0);
  await p.ui.updPush();
  assert.deepEqual(p.posts,[{endpoint:"push/groups/add",payload:{group_ids:all}}]);
  assert.deepEqual(p.errors,[]);
});

test("destructive text draft pins the graph revision across navigation",async()=>{
  const p=await page();
  p.server.revision="a".repeat(64);
  await p.render();
  p.pick("A");
  p.get("quick-ids").value=x;
  p.get("delete-monitors").onclick();
  p.server.revision="b".repeat(64);
  await p.render();
  p.server.save=()=>({ok:false,error:"监控关系已变化",status:409});
  await p.confirm();
  assert.equal(p.posts.length,1);
  assert.equal(p.posts[0].payload.graph_revision,"a".repeat(64));
  assert.match(p.get("draft-status").textContent,/已变化/);
});

test("repair check keeps the expected digest and sends no ticket",async()=>{
  const p=await page();
  p.server.save=()=>({matches:true});
  assert.equal(await p.ui.verifyMaintenance({kind:"repair",expected:"abc",token:"old"}),true);
  assert.deepEqual(p.posts[0].payload,{kind:"repair",target_digest:"abc",verify_only:true});
});

test("daily ranking draft keeps unverified subscriptions after a partial save", async () => {
  const p = await page();
  const d = p.server.push = {rank_push_hour:8, rank_push_minute:30, rank_push_all:false,
    all_groups:["A","B"], rank_push_groups:["A"]};
  await p.ui.navigateTo("push");
  p.ui.togGroup("A",false);
  p.ui.togGroup("B",true);
  p.get("push-rank-scope").value = "global";
  p.get("push-hour").value = "9";
  assert.equal(p.posts.length,0);
  assert.equal(p.unload(),true);
  p.server.save = () => {
    switch (p.posts.at(-1).endpoint) {
      case "push/update": d.rank_push_hour=9; break;
      case "push/groups/remove": d.rank_push_groups=[]; break;
      case "push/rank-scope": d.rank_push_all=true; break;
      default: return {ok:false,error:"fixture"};
    }
    return {ok:true};
  };
  await p.ui.updPush();
  assert.equal(p.unload(),true);
  assert.equal(p.get("push-status").textContent,"订阅 1 群");
  p.server.save = () => {d.rank_push_groups=["B"];return {ok:true}};
  await p.ui.updPush();
  assert.deepEqual(p.posts.map(row=>row.endpoint),["push/update","push/groups/remove",
    "push/rank-scope","push/groups/add","push/groups/add"]);
  assert.equal(p.unload(),false);
});

test("settings key editor posts only edited slots and never masked values", async () => {
  const p = await page();
  p.server.report=()=>keyReport();
  p.server.settings={steam_api_key:"******",fixed_poll_interval:60};
  await p.ui.navigateTo("settings");
  p.get("replace-key-2").value="replacement";
  p.get("cfg-steam_api_key").value="another";
  p.server.save=()=>({ok:false,error:"stale"});
  await p.ui.saveSet();
  assert.deepEqual(p.posts,[{endpoint:"settings/update",payload:{key_edits:{
    revision:keyRevision,slots:{"2":"replacement"},add:"another"}}}]);
  assert.equal(p.get("replace-key-2").value,"replacement");
  assert.equal(p.get("content").inert,false);
});

test("settings submit changed select values without overwriting unrelated options", async () => {
  const p=await page();
  p.server.settings={owned_games_notify_style:"auto",price_region:"CN"};
  await p.ui.navigateTo("settings");
  p.get("cfg-owned_games_notify_style").value="compact";
  p.server.save=()=>({ok:true});
  await p.ui.saveSet();
  assert.deepEqual(p.posts,[{endpoint:"settings/update",payload:{owned_games_notify_style:"compact"}}]);
});
