"use strict";

// Run explicitly: node tests/integration/group-page.browser.js <path-to-chrome>
// Chrome is a foreground test child. No HTTP server, network, real SDK or bot data.
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {spawn} = require("node:child_process");
const {once} = require("node:events");
const fs = require("node:fs");
const path = require("node:path");
const {setTimeout: delay} = require("node:timers/promises");
const root = path.resolve(__dirname, "../../pages/steam-monitor");
const origin = "https://steam-monitor.invalid";
const x = "76561198000000001", y = "76561198000000002";
const bridgeSource = scenario => "(" + mockBridge.toString() + ")('" + x + "','" + y + "'," + scenario + ")";

async function chrome(t, scenario = null) {
  const exe = process.argv[2];
  assert.ok(exe && path.isAbsolute(exe) && fs.statSync(exe).isFile(), "Pass the absolute Chrome executable path");
  const profile = fs.mkdtempSync(path.join(__dirname, ".chrome-test-"));
  const child = spawn(exe, [
    "--headless=new", "--remote-debugging-pipe", "--user-data-dir=" + profile,
    "--no-first-run", "--no-default-browser-check", "--disable-background-networking",
    "--disable-sync", "--disable-component-update", "--disable-extensions",
    "--disable-breakpad", "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND",
    "--disable-gpu", "--disable-crash-reporter", "--enable-logging=stderr",
    "--window-size=1440,1000", "about:blank",
  ], {stdio: ["ignore", "ignore", "pipe", "pipe", "pipe"], windowsHide: true});
  const closed = once(child, "close");
  const diagnostics = [];
  child.stderr.setEncoding("utf8").on("data", chunk => {
    for (const line of chunk.split(/\r?\n/)) {
      if (/FATAL|ERROR|Check failed/i.test(line)) {
        diagnostics.push(line.replaceAll(profile, "<test-profile>").slice(0, 240));
        if (diagnostics.length > 5) diagnostics.shift();
      }
    }
  });
  const pending = new Map(), handlers = new Map(), errors = [];
  let seq = 0, buffer = "";
  function send(method, params = {}, sessionId) {
    return new Promise((resolve, reject) => {
      const id = ++seq;
      const timer = setTimeout(() => reject(Error("Chrome timeout: " + method)), 10000);
      pending.set(id, msg => {
        clearTimeout(timer);
        if (msg.error) reject(Error(method + ": " + msg.error.message));
        else resolve(msg.result);
      });
      child.stdio[3].write(JSON.stringify({id, method, params, sessionId}) + "\0");
    });
  }
  child.stdio[4].setEncoding("utf8").on("data", chunk => {
    const frames = (buffer + chunk).split("\0");
    buffer = frames.pop();
    for (const frame of frames) {
      const msg = JSON.parse(frame);
      if (msg.id) {
        pending.get(msg.id)?.(msg);
        pending.delete(msg.id);
      } else if (handlers.has(msg.method)) {
        Promise.resolve(handlers.get(msg.method)(msg.params)).catch(e => errors.push(e.message));
      }
    }
  });
  child.once("exit", code => {
    for (const reply of pending.values()) reply({error: {message: "Chrome exited: " + code}});
    pending.clear();
  });
  t.after(async () => {
    const stop = setTimeout(() => child.kill(), 4000);
    try {
      if (child.exitCode === null && child.pid) await send("Browser.close");
    } finally {
      await closed;
      clearTimeout(stop);
      if (child.exitCode) t.diagnostic(diagnostics.join("\n") || "No Chrome stderr diagnostics");
      if (path.dirname(profile) === __dirname && path.basename(profile).startsWith(".chrome-test-")) {
        fs.rmSync(profile, {recursive: true, maxRetries: 6});
        assert.ok(!fs.existsSync(profile), "Temporary profile not removed");
      }
    }
  });
  t.diagnostic((await send("Browser.getVersion")).product);
  const {targetInfos} = await send("Target.getTargets");
  const targetId = targetInfos.find(item => item.type === "page").targetId;
  const {sessionId} = await send("Target.attachToTarget", {targetId, flatten: true});
  const call = (method, params) => send(method, params, sessionId);
  const resources = new Map();
  for (const name of ["index.html", "style.css", "group-draft.js", "management.js", "diagnostics.js", "app.js"]) {
    const mime = name.endsWith(".html") ? "text/html" : name.endsWith(".css") ? "text/css" : "text/javascript";
    resources.set(origin + "/" + name, [mime, fs.readFileSync(path.join(root, name))]);
  }
  resources.set(origin + "/api/plugin/page/bridge-sdk.js", ["text/javascript",
    Buffer.from(bridgeSource(scenario))]);
  handlers.set("Fetch.requestPaused", ({requestId, request}) => {
    const asset = resources.get(request.url);
    if (!asset) return call("Fetch.failRequest", {requestId, errorReason: "BlockedByClient"});
    return call("Fetch.fulfillRequest", {requestId, responseCode: 200,
      responseHeaders: [{name: "Content-Type", value: asset[0] + "; charset=utf-8"}],
      body: asset[1].toString("base64")});
  });
  handlers.set("Runtime.exceptionThrown", ({exceptionDetails: d}) => errors.push(d.exception?.description || d.text));
  await call("Page.enable");
  await call("Runtime.enable");
  await call("Fetch.enable", {patterns: [{urlPattern: "*"}]});
  const evaluate = async expression => {
    const r = await call("Runtime.evaluate", {expression, awaitPromise: true, returnByValue: true});
    if (r.exceptionDetails) throw Error(r.exceptionDetails.exception?.description || r.exceptionDetails.text);
    return r.result.value;
  };
  async function wait(condition) {
    for (let i = 0; i < 100; i++) {
      assert.deepEqual(errors, []);
      if (await evaluate(condition)) return;
      await delay(25);
    }
    throw Error("Timed out: " + condition + " | " + await evaluate("document.body.innerText.slice(-350)"));
  }
  const loaded = new Promise(resolve => handlers.set("Page.loadEventFired", resolve));
  await call("Page.navigate", {url: origin + "/index.html"});
  await loaded;
  await wait('!!document.querySelector("#dash-tabs")');
  return {call, handlers, evaluate, wait, errors};
}

// Installed only in place of the SDK; all actions below use the page's own DOM.
function mockBridge(x, y, scenario) {
  window.echarts = {getInstanceByDom: () => null, init: () => ({setOption() {}, resize() {}})};
  const alpha = {sid: x, name: "Alpha", steam_name: "Alpha", gameid: "42"};
  const beta = {sid: y, name: "Beta", steam_name: "Beta", personastate: 1};
  const push = p => ({...p, is_push_group: true});
  const groups = {A: [alpha], B: [push(alpha), beta], C: [push(beta)]};
  const bindings = [];
  const settings = {steam_group_mapping: [x + "|123"], rank_push_hour: 8, rank_push_minute: 30};
  const joined_groups = Array.from("ABCDE", id => ({
    id, name: "群" + id, session: "bot:GroupMessage:0_" + id, platform: "bot",
  }));
  window.fixture = {reads: [], posts: [], unexpected: []};
  const f = window.fixture;
  const api = scenario?.(f, groups, joined_groups, alpha, beta, push);
  window.AstrBotPluginPage = {
    ready: async () => ({isDark: true}),
    async apiGet(key, params) {
      f.reads.push(key);
      if (api?.list && key === "groups/backups") return api.list();
      if (api?.preferences && key === "groups/notifications") return api.preferences(params.group_id);
      if (key === "test/steam/keys") return {revision:"local",keys:[]};
      if (key === "groups") return structuredClone(f.compact || {groups});
      if (key === "groups/health") {
        if (f.healthError) throw new Error("fixture-internal-error");
        return structuredClone({group_count: 3, player_count: 2, issues: f.issues});
      }
      if (key === "groups/names") return structuredClone({joined_groups, available_count: 1, platform_count: 1});
      if (key === "bindings") return structuredClone({bindings});
      if (key === "settings" || key === "settings/mapping" || key === "push/settings") return structuredClone(settings);
      if (!key.startsWith("players/avatar/") && !["dashboard/stats", "dashboard/rank-image", "gantt/data"].includes(key))
        f.unexpected.push(key);
      return {};
    },
    async apiPost(key, data) {
      f.posts.push(structuredClone({key, data}));
      if (api?.post && key.startsWith("groups/backups")) return api.post(key, data);
      if (f.fail) return {ok: false, error: "模拟写盘失败"};
      if (f.hold) await new Promise(resolve => { f.release = resolve; });
      if (api?.savePreferences && key === "groups/notifications") return api.savePreferences(data);
      switch (key) {
        case "groups/change-batch":
          Object.assign(groups, {A: [push(alpha)], B: [beta], D: [alpha], E: [push(beta)]});
          break;
        case "bindings/add": bindings.push({...data}); break;
        case "bindings/update": bindings.find(b => b.qq === data.qq).nickname = data.nickname; break;
        case "bindings/delete": bindings.splice(bindings.findIndex(b => b.qq === data.qq), 1); break;
        case "groups/delete-group": delete groups[data.group_id]; break;
        case "groups/import-batch":
          return {ok: true, imported: 1, primary: 0, push: 1, skipped: 0,
            errors: data.text.includes("bad") ? ["第 4 行格式错误"] : []};
        case "settings/update":
        case "push/update": Object.assign(settings, data); break;
        default: f.unexpected.push(key);
      }
      return {ok: true, ...data};
    },
  };
}

// Only committed server records survive reload, never drafts or injected failures.
function notificationScenario(f, groups) {
  const key = "mock-notifications";
  const records = JSON.parse(sessionStorage.getItem(key) || "{}");
  function preferences(gid) {
    if (!Object.hasOwn(groups, gid)) throw {status: 404};
    const record = records[gid];
    return {
      group_id: gid, players: groups[gid].map(p => p.sid), rank_subscribed: false, readonly: false,
      revision: "mock-revision-" + (record?.version ?? 0), settings: structuredClone(record?.settings ?? {}),
      defaults: {notify_quiet_hours: "23,8", types: {
        start: true, end: true, online: false, offline: false, network: true,
        owned: false, achievement: true, rank: true,
      }},
    };
  }
  function replace(gid, settings) {
    records[gid] = {version: (records[gid]?.version ?? 0) + 1, settings: structuredClone(settings)};
    sessionStorage.setItem(key, JSON.stringify(records));
  }
  f.changePreferences = () => replace("B", {types: {rank: false}});
  return {
    preferences(gid) {
      if (f.failRead) throw Error("private-fixture");
      return preferences(gid);
    },
    savePreferences({group_id, revision, settings}) {
      if (revision !== preferences(group_id).revision) throw {status: 409, message: "private-fixture"};
      replace(group_id, settings);
      return {ok: true, changed: true, ...preferences(group_id)};
    },
  };
}

// This function is serialized into the mock SDK, not loaded by the plugin.
// Only simulated server records survive Page.reload; tickets live in this closure.
function backupScenario(f, groups, directory, alpha, beta, push) {
  const x = alpha.sid, y = beta.sid;
  const saved = JSON.parse(sessionStorage.getItem("mock-server") || "null");
  const copies = saved?.copies || [];
  for (const id of Object.keys(groups)) delete groups[id];
  Object.assign(groups, saved?.groups || {10: [alpha], 20: [beta, push(alpha)]});
  directory.splice(0, directory.length, ...["10", "20"].map(id => ({
    id, name: "群" + id, session: "bot:GroupMessage:0_" + id, platform: "bot",
  })));
  const persist = () => sessionStorage.setItem("mock-server", JSON.stringify({groups, copies}));
  f.changeRoles = () => {
    Object.assign(groups, {10: [push(alpha)], 20: [beta, alpha]});
    persist();
  };
  function snapshot(id) {
    const summary = {id, valid: true, version: 1, group_count: 2, player_count: 2,
      created_at: "2026-12-20T22:00:0" + copies.length + "Z"};
    copies.unshift({summary, groups: structuredClone(groups)});
    persist();
    return structuredClone(summary);
  }
  const view = (primary, push) => ({primary, push, registered: true, session: true,
    monitor: null, achievement: null});
  const preview = {
    changed: true, issues: [],
    players: [{steamid: x, before: {primary: "20", routes: ["10"]}, after: {primary: "10", routes: ["20"]},
      added: ["20"], removed: ["10"], bindings: {added: 0, removed: 0, renamed: 0, nickname: "private-fixture"}}],
    groups: [
      {group_id: "10", before: view([], [x]), after: view([x], []), session_changed: false},
      {group_id: "20", before: view([y, x], []), after: view([y], [x]), session_changed: false},
    ],
    high_impact: {removed_groups: 0, switched: 1, stopped: 0, removed_routes: 1, removed_bindings: 0, changed_sessions: 0},
  };
  let ticket, sequence = 0;
  const denied = {status: 403, error: "private-fixture"};
  return {
    list() {
      if (f.denyList) throw denied;
      if (f.failRead) throw Error("private-fixture");
      return {backups: [...copies.map(c => ({...c.summary, session: "private-fixture"})),
        {id: "d".repeat(32), valid: false, error: "private-fixture"}]};
    },
    post(key, data) {
      if (key === "groups/backups") return {ok: true, backup: snapshot("a".repeat(32))};
      const target = copies.find(c => c.summary.id === data.backup_id);
      if (!target) throw {status: 409};
      if (key === "groups/backups/preview") {
        ticket = String(++sequence).padStart(64, "c");
        return {ok: true, preview: structuredClone(preview), token: ticket, expires_in: 180};
      }
      if (!ticket || data.token !== ticket) throw {status: 409};
      ticket = null;
      if (key === "groups/backups/cancel") return {ok: true};
      if (key !== "groups/backups/confirm" || data.confirmed !== true) throw {status: 400};
      if (f.denyConfirm) throw denied;
      const before_backup = snapshot("e".repeat(32));
      Object.assign(groups, structuredClone(target.groups));
      persist();
      return {ok: true, before_backup, preview: structuredClone(preview)};
    },
  };
}

async function center(selector) {
  const e = document.querySelector(selector);
  e.scrollIntoView({block: "center", behavior: "instant", inline: "nearest"});
  // Inner-container scrolling updates layout before Chrome's input hit-test surface.
  // Wait for paint, then measure once. Never retry a missed click or a write.
  await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  const r = e.getBoundingClientRect(), x = r.left + r.width / 2, y = r.top + r.height / 2;
  if (e.disabled || e.closest("[inert]") || !e.contains(document.elementFromPoint(x, y))) return null;
  return {x, y};
}

async function browserControls(t, scenario) {
  const {call, handlers, evaluate: ev, wait, errors} = await chrome(t, scenario);
  const el = selector => "document.querySelector(" + JSON.stringify(selector) + ")";
  const get = (selector, prop = "textContent") => ev(el(selector) + "." + prop);
  const ready = selector => wait("!!" + el(selector));
  const writes = () => ev("fixture.posts");
  const count = async n => assert.equal((await writes()).length, n);
  async function fits(...selectors) {
    for (const selector of selectors) {
      const layout = await ev(`(() => {
        const e = ${el(selector)}, r = e.getBoundingClientRect();
        return {visible: e.checkVisibility() && r.height > 0 && r.width > 0,
          onScreen: r.left >= 0 && r.right <= innerWidth, overflow: e.scrollWidth - e.clientWidth};
      })()`);
      assert.ok(layout.visible && layout.onScreen && layout.overflow <= 1,
        selector + " layout: " + JSON.stringify(layout));
    }
  }
  async function click(selector, twice = false) {
    await ready(selector);
    const position = "(" + center.toString() + ")(" + JSON.stringify(selector) + ")";
    const point = await ev(position);
    assert.ok(point, "Not clickable: " + selector);
    for (let i = 1; i <= (twice ? 2 : 1); i++) {
      for (const type of ["mousePressed", "mouseReleased"]) {
        await call("Input.dispatchMouseEvent", {type, ...point, button: "left", clickCount: i});
      }
    }
  }
  async function input(selector, value) {
    await ready(selector);
    const field = el(selector);
    assert.ok(await ev(field + ".checkVisibility() && !" + field + ".disabled"), selector);
    await ev(field + ".value=" + JSON.stringify(value) + ";" +
      field + ".dispatchEvent(new Event(" + (await get(selector, "tagName") === "SELECT" ?
        "'change'" : "'input'") + ", {bubbles:true}))");
  }
  const nav = page => click('[data-page="' + page + '"]');
  const player = id => '.monitor-player[data-sid="' + id + '"]';
  const yes = twice => click("#page-dialog.show .btn-primary", twice);
  const no = () => click("#page-dialog.show button:not(.btn-primary)");
  const submit = async () => { await click("#draft-submit"); await yes(); };
  const settled = () => ready("#monitored-panel:not([inert])");
  const last = async (n, key) => {
    await count(n);
    const entry = (await writes()).at(-1);
    assert.equal(entry.key, key);
    return entry.data;
  };

  return {call, handlers, ev, wait, errors, el, get, ready, writes, count, fits, click, input, nav,
    player, yes, no, submit, settled, last};
}

// The benchmark imports the offline harness without registering the interaction suite.
module.exports = {chrome, bridgeSource, notificationScenario};

if (require.main === module) test("new user guidance, navigation and first preview in Chrome", async t => {
  const {call,ev,wait,errors,ready,fits,click,input,nav,get,count,no}=await browserControls(t,
    function empty(f,groups) { for(const key of Object.keys(groups)) delete groups[key]; });
  await nav("groups");
  await ready("#joined-groups input");
  assert.match(await get("#monitor-players"),/还没有监控玩家/);
  await click("#first-use summary");
  await fits("#first-use",".group-jumps");
  assert.match(await get("#first-use"),/主群.*分发群/s);
  await call("Emulation.setDeviceMetricsOverride",{width:375,height:812,deviceScaleFactor:1,mobile:true});
  await ev('document.documentElement.dataset.theme="light"');
  await fits("#first-use","#group-filters",".group-jumps","#quick-mode","#quick-target");
  await click("#jump-players");
  await click("#scope-guide summary");
  await click("#edit-guide summary");
  await fits("#scope-guide","#edit-guide");
  await click("#jump-bind");
  assert.equal(await ev("document.activeElement.id"),"bind-title");
  await click("#jump-notify");
  await fits("#notify-load","#notify-panel");
  await click("#jump-maintain");
  await fits("#group-maintenance","#health-check");
  await click("#jump-import");
  await ready("#cfg-mapping:enabled");
  await fits("#cfg-mapping");
  await input("#quick-ids",x);
  assert.match(await get("#quick-target"),/还差目标群/);
  await click('#joined-groups input[value$="_A"]');
  await click("#add-monitors");
  await click("#jump-draft");
  await fits("#draft-notice","#draft-submit");
  assert.match(await get("#draft-notice"),/第 3 步/);
  await click("#draft-submit");
  await no();
  await wait('!document.querySelector("#draft-undo").disabled');
  await click("#draft-undo");
  assert.equal(await get("#quick-ids","value"),x);
  await count(0);
  assert.deepEqual(await ev("fixture.unexpected"),[]);
  assert.deepEqual(errors,[]);
  t.diagnostic("Zero players, desktop and 375px: open help, jump to sections, preview, cancel and resume, no POST");
});

if (require.main === module) test("offline group management in Chrome", {timeout: 90000}, async t => {
  const {call, handlers, ev, wait, errors, el, get, ready, writes, count, fits, click, input, nav,
    player, yes, no, submit, settled, last} = await browserControls(t);
  const healthReads = () => ev('fixture.reads.filter(k => k === "groups/health").length');
  const preview = sid => get('#draft-items [data-sid="' + sid + '"] > div:first-child');
  const box = id => '#route-list input[value$="_' + id + '"]';
  const row = id => '.relation-row:has(input[value$="_' + id + '"])';
  const pick = id => click('#joined-groups input[value$="_' + id + '"]');
  await nav("groups");
  await ready("#joined-groups input");
  assert.equal(await get("#content section:first-of-type h3"),"添加监控");
  assert.equal(await get("#quick-input","open"),true);
  assert.equal(await get("#draft-panel","hidden"),true);
  const entry=["#group-filters","#group-search","#joined-groups","#quick-ids","#add-monitors","#monitored-panel","#group-detail"];
  await fits(...entry);
  await call("Emulation.setDeviceMetricsOverride", {width:412,height:915,deviceScaleFactor:1,mobile:true});
  await fits(...entry,"#sidebar","#group-sort","#quick-mode","#monitor-search");
  assert.ok(await ev('document.querySelector("#content").clientWidth>=400'));
  await input("#group-sort","new");
  assert.match(await get("#joined-groups label"), /群D/);
  await pick("D");
  await input("#quick-ids",x);
  await click("#add-monitors");
  await fits("#group-filters + #draft-panel","#draft-undo","#draft-submit");
  assert.equal(await get("#group-filters","inert"),true);
  assert.match(await get("#draft-items"),/群D.*0_D/);
  await click("#draft-undo");
  assert.ok(await ev('document.activeElement.id==="quick-ids"'));
  assert.equal(await get("#draft-review","open"),false);
  assert.equal(await get("#quick-ids","value"),x);
  assert.ok(await get('#joined-groups input[value$="_D"]',"checked"));
  await input("#quick-ids","");
  await click("#clear-groups");
  assert.equal(await get("#selected-groups","childElementCount"),0);
  await input("#group-sort","active");
  await count(0);
  await call("Emulation.clearDeviceMetricsOverride");
  t.diagnostic("Add first on desktop and 412px: select, preview, return to input with target retained, 0 POST");
  await input("#group-search", "群A");
  await pick("A");
  await input("#group-search", "群B");
  await pick("B");
  assert.equal(await get("#selected-groups", "childElementCount"), 2);
  await input("#monitor-coverage", "common");
  await input("#monitor-role", "push");
  assert.ok(await ev(el(player(x)) + " && !" + el(player(y))));
  await input("#monitor-coverage", "partial");
  assert.equal(await ev("document.querySelectorAll('.monitor-player').length"), 0);
  await input("#monitor-role", "primary");
  assert.ok(await ev(el(player(y)) + " && !" + el(player(x))));
  await click("#clear-groups");
  await input("#group-search", "");
  await input("#monitor-search", "Alpha");
  await click(player(x) + " input");
  await input("#monitor-search", "Beta");
  await click(player(y) + " input");
  assert.match(await get("#player-count"), /已选 2.*隐藏 1/);
  assert.ok(await get(box("C"), "indeterminate"));
  await click(box("C"));
  assert.ok(await get(box("C"), "checked"));
  await click(box("C"));
  await click(row("C") + " button:first-of-type");
  assert.ok(await get(box("C"), "indeterminate"));
  assert.ok(await get("#draft-submit", "disabled"));
  await click(row("D") + " button:last-of-type");
  await click(player(y) + " button");
  await click(row("C") + " button:last-of-type");
  await click("#keep-old");
  assert.match(await get("#draft-items"), /自动补齐/);
  assert.match(await get("#draft-items"), /移除原主群/);
  await click("#draft-summary");
  assert.match(await get("#draft-summary"), /切主 2 人.*1 人移除原主群/);
  assert.match(await get("#draft-items .draft-warning"), /Beta.*移除原主群 B.*不再接收/);
  await click("#draft-submit");
  assert.match(await get("#page-dialog-title"), /切主 2 人.*1 人移除原主群/);
  assert.ok((await get("#page-dialog-title")).includes(await preview(y)));
  await no();
  await click("#draft-clear");
  await yes();
  await count(0);
  t.diagnostic("Filters, cross-search, half-selection/restore, bulk + individual switch: 0 POST");

  await input("#monitor-search", "");
  await click(player(x) + " button");
  await click(box("D"));
  await click(box("B"));
  await click(row("D") + " button:last-of-type");
  await input("#monitor-search", "Beta");
  await click(player(y) + " button");
  await click(box("E"));
  const beforeStop = await get("#draft-items");
  await click("#remove-players");
  assert.match(await get("#draft-items .draft-warning"), /Beta.*原主群 B，分发 C → 无监控，无分发.*清理绑定/);
  await click("#draft-submit");
  assert.match(await get("#page-dialog-title"), /停止监控 1 人（同时清理绑定）/);
  await no();
  await click("#draft-undo");
  assert.equal(await get("#draft-items"), beforeStop);
  assert.match(await get("#draft-summary"), /停止监控 0 人/);
  assert.equal(await ev('document.querySelectorAll("#draft-items .draft-warning").length'), 0);
  await click('[onclick="refreshGroupNames()"]');
  await wait('fixture.reads.filter(k=>k==="groups/names").length===2');
  const draft = await get("#draft-items");
  assert.equal(draft, beforeStop);
  assert.match(draft, /筛选外.*Alpha.*移除分发.*B.*切主至.*D.*原主群转分发/s);
  assert.match(draft, /Beta.*新增分发.*E/s);
  const alphaLine = await preview(x), betaLine = await preview(y);
  assert.match(alphaLine, /筛选外.*Alpha.*原主群 A，分发 B → 主群 D，分发 A/);
  assert.match(betaLine, /Beta.*原主群 B，分发 C → 主群 B，分发 C、E/);
  assert.match(await get("#draft-count"), /2 位玩家.*筛选外 1 位/);
  t.diagnostic("Drop-primary and full-stop warnings, cancel, undo and directory refresh checked");

  assert.equal(await healthReads(), 0);
  const issues = [
    {code: "directory_unknown", group_id: "A"},
    {code: "left_group", group_id: "C"},
    {code: "duplicate_push", group_id: "B", steamid: x},
    {code: "capacity_full", group_id: "B", size: 1, limit: 1},
  ];
  await ev("fixture.issues=" + JSON.stringify(issues));
  await click("#health-check");
  await ready("#health-report[open]:not([hidden])");
  assert.match(await get("#health-status"), /已保存.*不含草稿.*3 个群.*2 位玩家.*4 项/);
  const healthLines = await ev('Array.from(document.querySelectorAll("#health-items li"), e => e.innerText)');
  assert.equal(healthLines.length, 4);
  assert.match(healthLines[0], /目录未知.*尚未确认.*群 A/s);
  assert.doesNotMatch(healthLines[0], /已退群/);
  assert.match(healthLines[1], /已退群.*群 C/s);
  assert.match(healthLines[2], /重复分发.*群 B.*玩家 Alpha/s);
  assert.match(healthLines[3], /容量已满.*主监控 1 \/ 1/s);
  const panels = ["#health-check", "#health-status", "#health-items", "#draft-summary", "#draft-items"];
  await fits(...panels);
  await call("Emulation.setDeviceMetricsOverride", {width: 720, height: 800, deviceScaleFactor: 1, mobile: false});
  assert.equal(await ev("innerWidth"), 720);
  await fits(...panels);
  await click("#health-report summary");
  assert.equal(await get("#health-report", "open"), false);
  await ev("fixture.healthError=true");
  await click("#health-check");
  await ready("#health-check:enabled");
  assert.match(await get("#health-status"), /失败.*重试/);
  assert.doesNotMatch(await get("#health-status"), /fixture-internal-error/);
  assert.ok(await get("#health-report", "hidden"));
  assert.equal(await get("#health-items", "childElementCount"), 0);
  await ev("fixture.healthError=false;fixture.issues=[]");
  await click("#health-check");
  await ready("#health-check:enabled");
  assert.match(await get("#health-status"), /未发现异常/);
  assert.equal(await healthReads(), 3);
  assert.equal(await get("#draft-items"), draft);
  assert.equal(await get("#monitor-search", "value"), "Beta");
  await count(0);
  t.diagnostic("Desktop and 720px review/health layout, diagnosis, failure and refresh: 3 GET, 0 POST");
  await click("#draft-submit");
  await fits("#page-dialog-title");
  const confirmation = await get("#page-dialog-title");
  assert.match(confirmation, /筛选外 1 位.*切主 1 人/s);
  assert.ok(confirmation.includes(alphaLine) && confirmation.includes(betaLine));
  await no();
  await call("Emulation.clearDeviceMetricsOverride");
  await nav("push");
  await no();
  const dialogs = [];
  handlers.set("Page.javascriptDialogOpening", async ({type}) => {
    dialogs.push(type);
    await call("Page.handleJavaScriptDialog", {accept: false});
  });
  await call("Page.reload");
  await wait("!!document.querySelector('#draft-items')");
  assert.deepEqual(dialogs, ["beforeunload"]);
  assert.equal(await get("#draft-items"), draft);
  await count(0);
  t.diagnostic("Cancel submit, navigation and native beforeunload: 0 POST, draft intact");

  await ev("fixture.hold=true");
  await click("#draft-submit");
  await yes(true);
  await wait("!!fixture.release");
  assert.ok(await get("#draft-submit", "disabled"));
  const batch = await last(1, "groups/change-batch");
  assert.deepEqual(batch.additions, {D: {platform: "bot", players: [x]}, E: {platform: "bot", players: [y]}});
  assert.deepEqual(batch.per_player, {[x]: ["B"], [y]: []});
  assert.deepEqual(batch.preferred, {[x]: "D"});
  assert.deepEqual(batch.keep_old_by_player, {[x]: true});
  await ev("fixture.hold=false;fixture.release()");
  await settled();
  await input("#monitor-search", "");
  assert.match(await get(player(x)), /主群：D/);
  assert.match(await get("#health-status"), /重新检查/);
  assert.equal(await healthReads(), 3);
  assert.equal(await get("#draft-items", "childElementCount"), 0);
  await count(1);
  t.diagnostic("Mixed double confirmation: 1 groups/change-batch; exact pairs and read-back checked");

  await click(player(x) + " button[aria-pressed=false]");
  await click(box("C"));
  const failed = await get("#draft-items");
  await ev("fixture.fail=true");
  await submit();
  await settled();
  assert.match(await get("#draft-status"), /模拟写盘失败/);
  assert.equal(await get("#draft-items"), failed);
  assert.equal(await get("#draft-submit", "disabled"), false);
  await last(2, "groups/edit-routes");
  await ev("fixture.fail=false");
  await click("#draft-undo");
  assert.ok(await get("#draft-submit", "disabled"));
  t.diagnostic("Explicit failure: 1 groups/edit-routes, no retry, editable draft retained");

  await click("#group-list .group-list-item:first-child");
  assert.match(await get("#group-detail"), /Alpha.*游戏中/s);
  await click('#group-detail [title="绑定QQ"]');
  await input("#bind-qq", "fixture-account");
  await click("#bind-confirm");
  await settled();
  assert.equal((await last(3, "bindings/add")).steamid, x);
  await click('#group-detail [title="点击修改备注"]');
  await input("#page-dialog-input", "浏览器备注");
  await yes();
  await settled();
  assert.equal((await last(4, "bindings/update")).nickname, "浏览器备注");
  assert.match(await get("#group-detail"), /浏览器备注/);
  await click('#group-detail [title="解绑"]');
  await no();
  await count(4);
  await click('#group-detail [title="解绑"]');
  await yes();
  await settled();
  await last(5, "bindings/delete");
  await ready('#group-detail [title="绑定QQ"]');
  t.diagnostic("Detail, binding add/update/delete: 1 POST each, cancelled unbind: 0");

  await click('#group-detail [onclick^="prepareGroupInput"]');
  assert.equal(await get("#quick-group", "value"), "A");
  const session = "custom:GroupMessage:42_external";
  const lines = "# sample\n" + x + " openid note\n\nbad";
  await input("#quick-group", session);
  await input("#quick-mode", "lines");
  await input("#quick-ids", lines);
  await click("#add-monitors");
  await nav("push");
  await yes();
  await ready("#push-hour");
  await nav("groups");
  await ready("#quick-ids");
  assert.equal(await get("#quick-ids", "value"), lines);
  await submit();
  await settled();
  assert.deepEqual(await last(6, "groups/import-batch"), {group_ids: [session], text: lines});
  assert.match(await get("#quick-result"), /部分成功.*第 4 行/s);
  assert.ok(await get("#draft-submit", "disabled"));
  await pick("E");
  await pick("D");
  await input("#quick-mode", "ids");
  await input("#quick-ids", [x, y, x, y].join("，"));
  await click("#add-monitors");
  await submit();
  await settled();
  assert.deepEqual(await last(7, "groups/import-batch"), {
    group_ids: ["bot:GroupMessage:0_E", "bot:GroupMessage:0_D"], text: x + "\n" + y,
  });
  t.diagnostic("Manual session/partial import and ordered deduplicated import: 1 POST each");

  await click("#group-list .group-list-item:first-child button");
  await click("#draft-submit");
  assert.match(await get("#page-dialog-title"), /整群删除.*移除此群分发/s);
  await no();
  await count(7);
  await submit();
  await settled();
  const removed = await last(8, "groups/delete-group");
  assert.equal(removed.group_id, "A");
  assert.deepEqual(Object.keys(removed.snapshot), [x]);
  assert.match(await get("#quick-result"), /已清理群 A/);
  assert.match(await get("#group-detail"), /Beta.*在线/s);
  t.diagnostic("Whole group delete: cancelled 0, confirmed 1 with reviewed snapshot");

  await click("#advanced-import > summary");
  await ready("#cfg-mapping:enabled");
  const original = x + "|123", added = y + "|bot:GroupMessage:0_456";
  assert.equal(await get("#cfg-mapping", "value"), original);
  await input("#cfg-mapping", [original, added, added].join("\n"));
  await click("#mapping-stage");
  await submit();
  await settled();
  assert.deepEqual(await last(9, "settings/update"), {steam_group_mapping: [original, added]});
  assert.equal(await get("#cfg-mapping", "value"), [original, added].join("\n"));
  await nav("settings");
  await ready("#permission-settings");
  assert.equal(await ev("document.querySelectorAll('#cfg-mapping,[id*=rank_push_hour],[id*=rank_push_minute],#push-hour,#push-min').length"), 0);
  t.diagnostic("Advanced mapping: 1 settings/update with only unique mapping rows; no duplicate settings editors");

  await nav("push");
  const save = '[onclick="updPush()"]';
  await input("#push-hour", "25");
  await input("#push-min", "60");
  await click(save);
  assert.match(await get(".toast-error:last-of-type"), /0–23.*0–59/);
  await count(9);
  for (const [h, m, n] of [[0, 0, 10], [23, 59, 11]]) {
    await input("#push-hour", String(h));
    await input("#push-min", String(m));
    await click(save);
    assert.deepEqual(await last(n, "push/update"), {rank_push_hour: h, rank_push_minute: m});
    await nav("settings");
    await ready("#permission-settings");
    await nav("push");
    await ready("#push-hour");
    assert.equal(await get("#push-hour", "valueAsNumber"), h);
    assert.equal(await get("#push-min", "valueAsNumber"), m);
  }
  assert.deepEqual(await ev("fixture.unexpected"), []);
  assert.deepEqual(errors, []);
  await count(11);
  t.diagnostic("25:60 rejected: 0; 00:00 and 23:59 saved/reopened: 1 each. Total 11 simulated POSTs.");
});

if (require.main === module) test("offline monitoring backup and confirmed restore in Chrome", {timeout: 90000}, async t => {
  const {call, handlers, ev, wait, errors, get, ready, count, fits, click, input, nav,
    player, no, submit, settled, last} = await browserControls(t, backupScenario);
  const endpoint = "groups/backups";
  const backup_id = "a".repeat(32);
  const target = '#backup-items button[aria-label="预览恢复备份 #aaaaaaaa"]';
  const listReads = () => ev('fixture.reads.filter(k => k === "groups/backups").length');
  const redacted = async () => {
    assert.equal(await ev('/private-fixture|c{63}|a{32}|e{32}/.test(document.body.innerHTML)'), false);
    assert.equal(await ev('/c{63}/.test(JSON.stringify([localStorage,sessionStorage]))'), false);
  };
  const openList = async () => {
    await click("#backup-panel summary");
    await ready("#backup-create:enabled");
  };
  const preview = async n => {
    await click(target);
    await ready("#draft-review[open]:not([hidden])");
    assert.deepEqual(await last(n, endpoint + "/preview"), {backup_id});
    assert.match(await get("#draft-count"), /恢复预览 #aaaaaaaa.*未写入/);
    assert.match(await get("#draft-items .draft-warning"), /切主 1.*移除分发 1/);
    assert.match(await get("#draft-items"), /主群 20，分发 10 → 主群 10，分发 20/);
    assert.ok(await get("#backup-create", "disabled"));
    assert.ok(await get("#draft-clear", "hidden"));
    await redacted();
  };
  const checkTicket = async (n, action, sequence) => {
    const data = await last(n, endpoint + "/" + action);
    assert.equal(data.token === String(sequence).padStart(64, "c"), true);
    delete data.token;
    assert.deepEqual(data, action === "cancel" ? {backup_id} : {backup_id, confirmed: true});
  };

  await nav("groups");
  await ready(player(x));
  assert.equal(await listReads(), 0);
  await openList();
  assert.match(await get("#backup-items"), /校验失败/);
  assert.equal(await ev("document.querySelectorAll('#backup-items button').length"), 0);
  await click("#backup-create");
  await ready(target);
  assert.deepEqual(await last(1, endpoint), {});
  assert.equal(await listReads(), 2);
  assert.match(await get("#backup-status"), /已创建备份 #aaaaaaaa.*共 2 份/);
  await fits("#backup-items", target, "#backup-status");
  await redacted();

  assert.equal(await get("#quick-input","open"),true);
  await input("#quick-ids", x);
  assert.ok(await get(target, "disabled"));
  await ev("fixture.denyList=true");
  await click("#backup-refresh");
  await ready("#backup-refresh:enabled");
  assert.match(await get("#backup-status"), /有权限的管理账号/);
  assert.equal(await get("#backup-items", "childElementCount"), 0);
  assert.equal(await get("#quick-ids", "value"), x);
  await redacted();
  await input("#quick-ids", "");
  await count(1);
  t.diagnostic("Create + list read-back; invalid row disabled; 403 clears stale rows and retains input");

  // Simulate an intervening change to the server, then reopen the real editor.
  await nav("dashboard");
  await ready("#dash-tabs");
  await ev("fixture.denyList=false;fixture.changeRoles()");
  await nav("groups");
  await ready(player(x));
  assert.match(await get(player(x)), /主群：20.*分发：10/);
  await openList();
  await preview(2);
  await fits("#draft-summary", "#draft-items");
  await call("Emulation.setDeviceMetricsOverride", {width: 412, height: 915, deviceScaleFactor: 1, mobile: true});
  assert.equal(await ev("innerWidth"), 412);
  await fits("#backup-items", target, "#backup-guard", "#draft-items", "#draft-submit", "#draft-undo");
  const lines = await get("#draft-items .draft-item");
  await click("#draft-submit");
  await ready("#page-dialog.show");
  await fits("#page-dialog-title", "#page-dialog .btn-primary");
  const dialog = await get("#page-dialog-title");
  assert.match(dialog, /先保存恢复前备份.*高影响：切主 1/s);
  for (const line of lines.split("\n")) assert.ok(dialog.includes(line));
  await redacted();
  await no();
  await count(2);
  assert.equal(await get("#draft-items .draft-item"), lines);
  await click("#draft-undo");
  await settled();
  await checkTicket(3, "cancel", 1);
  assert.match(await get("#draft-status"), /已取消恢复预览/);
  assert.match(await get(player(x)), /主群：20.*分发：10/);
  await call("Emulation.clearDeviceMetricsOverride");
  t.diagnostic("Desktop and 412px mobile review; declined dialog preserves preview, cancel consumes ticket");

  await preview(4);
  await ev("fixture.denyConfirm=true");
  await submit();
  await ready("#draft-read:not([hidden]):enabled");
  await checkTicket(5, "confirm", 2);
  assert.match(await get("#draft-status"), /恢复被拒绝.*有权限/);
  assert.ok(await get("#draft-submit", "disabled"));
  await redacted();
  await ev("fixture.denyConfirm=false");
  await click("#draft-read");
  await settled();
  assert.match(await get("#draft-status"), /原预览已失效/);
  assert.match(await get(player(x)), /主群：20.*分发：10/);
  await count(5);

  await preview(6);
  await ev("fixture.failRead=true");
  await submit();
  await ready("#draft-read:not([hidden]):enabled");
  await checkTicket(7, "confirm", 3);
  assert.match(await get("#draft-status"), /恢复已提交.*回读失败.*勿重复提交/);
  assert.ok(await get("#draft-submit", "disabled"));
  assert.ok(await get("#backup-create", "disabled"));
  await redacted();
  const start = await ev("fixture.reads.length");
  await ev("fixture.failRead=false");
  await click("#draft-read");
  await settled();
  const reads = await ev("fixture.reads.slice(" + start + ")");
  for (const key of ["groups", "bindings", endpoint, "groups/names"])
    assert.equal(reads.filter(k => k === key).length, 1, key);
  assert.match(await get("#draft-status"), /恢复完成.*恢复前备份 #eeeeeeee/);
  assert.match(await get(player(x)), /主群：10.*分发：20/);
  assert.ok(await get("#draft-read", "hidden"));
  await count(7);
  await redacted();
  assert.deepEqual(await ev("fixture.unexpected"), []);
  t.diagnostic("403 confirmation rejected; fresh confirmation followed by failed read-back, GET-only recovery");

  const loaded = new Promise(resolve => handlers.set("Page.loadEventFired", resolve));
  await call("Page.reload");
  await loaded;
  await ready("#dash-tabs");
  await nav("groups");
  await ready(player(x));
  assert.match(await get(player(x)), /主群：10.*分发：20/);
  assert.ok(await get("#draft-review", "hidden"));
  await openList();
  assert.match(await get("#backup-items"), /#eeeeeeee.*#aaaaaaaa/s);
  await redacted();
  await count(0);
  assert.deepEqual(await ev("fixture.unexpected"), []);
  assert.deepEqual(errors, []);
  t.diagnostic("Full reload: restored primary and route, protection and target visible, no replay");
});

if (require.main === module) test("offline notification preferences in Chrome", {timeout: 90000}, async t => {
  const {call, handlers, ev, wait, errors, get, ready, count, fits, click, input, nav,
    player, yes, no, submit, settled, last} = await browserControls(t, notificationScenario);
  const endpoint = "groups/notifications";
  const reads = () => ev('fixture.reads.filter(k => k === "groups/notifications").length');
  const review = () => get("#draft-items .draft-item");
  const value = id => get("#notify-" + id, "value");
  const load = async gid => {
    await input("#notify-target", gid);
    await click("#notify-load");
    await ready("#notify-editor:not([hidden]):not([inert])");
  };
  const open = async () => {
    await nav("groups");
    await ready(player(x));
    await click("#notify-panel summary");
    assert.equal(await reads(), 0);
    await load("B");
    assert.equal(await reads(), 1);
    assert.equal(await get("#notify-scope", "childElementCount"), 3);
  };
  const layout = async columns => {
    await fits("#notify-panel", "#notify-target", "#notify-load", "#notify-scope",
      "#notify-quiet", "#notify-hours", "#notify-kind-end", "#notify-reset");
    assert.equal(await ev('getComputedStyle(document.querySelector("#notify-row-end").parentElement)' +
      '.gridTemplateColumns.split(" ").length'), columns);
  };
  const redacted = async () => {
    assert.equal(await ev('/mock-revision-|private-fixture/.test(document.body.innerHTML)'), false);
    assert.deepEqual(await ev("fixture.unexpected"), []);
    assert.deepEqual(errors, []);
  };

  await open();
  await layout(2);
  assert.match(await get("#notify-effective"), /23:00 至 次日 8:00/);
  await input("#notify-kind-online", "on");
  const stale = await review();
  await ev("fixture.changePreferences()");
  await submit();
  await ready("#draft-read:not([hidden]):enabled");
  assert.deepEqual(await last(1, endpoint), {
    group_id: "B", revision: "mock-revision-0", settings: {types: {online: true}},
  });
  assert.ok(await get("#draft-submit", "disabled"));
  assert.match(await get("#draft-status"), /已变化/);
  await click("#draft-read");
  await ready("#draft-read[hidden]");
  assert.equal(await reads(), 2);
  assert.equal(await review(), stale);
  assert.match(await get("#draft-summary"), /已过期/);
  assert.ok(await get("#draft-submit", "disabled") && await get("#notify-editor", "inert"));
  await click("#draft-undo");
  await settled();
  assert.equal(await value("kind-rank"), "off");
  assert.equal(await value("kind-online"), "");
  await count(1);
  await redacted();
  t.diagnostic("Desktop: 409 retains the stale preview, read-only until discarded, no replay");

  await input("#notify-quiet", "window");
  await input("#notify-start-hour", "22");
  await input("#notify-kind-end", "off");
  await input("#notify-scope", x);
  assert.ok(await get("#notify-row-rank", "hidden"));
  assert.match(await get("#notify-kind-end option"), /继承.*关闭/);
  assert.match(await get("#notify-effective"), /22:00 至 次日 8:00/);
  assert.ok(await get("#monitored-panel", "inert") && await get("#notify-load", "disabled"));
  await call("Emulation.setDeviceMetricsOverride", {width: 412, height: 915, deviceScaleFactor: 1, mobile: true});
  assert.equal(await ev("innerWidth"), 412);
  await layout(1);
  await input("#notify-kind-end", "on");
  await input("#notify-quiet", "off");
  await click("#draft-undo");
  assert.equal(await value("quiet"), "");
  assert.equal(await value("kind-end"), "on");
  await input("#notify-quiet", "off");
  const lines = await review();
  assert.match(lines, /群默认.*22:00 至 次日 8:00.*结束游戏：继承 → 关闭/);
  assert.match(lines, /Alpha.*不静默.*结束游戏：继承 → 开启/);
  await fits("#draft-items", "#draft-submit", "#draft-undo");
  await click("#draft-submit");
  await ready("#page-dialog.show");
  await fits("#page-dialog-title", "#page-dialog .btn-primary");
  assert.ok((await get("#page-dialog-title")).includes(lines));
  await redacted();
  await no();
  await count(1);
  const payload = {group_id: "B", revision: "mock-revision-1", settings: {
    notify_quiet_hours: "22,8", types: {rank: false, end: false},
    players: {[x]: {notify_quiet_hours: "0,0", types: {end: true}}},
  }};
  await ev("fixture.fail=true");
  await submit();
  await ready("#draft-submit:enabled");
  assert.deepEqual(await last(2, endpoint), payload);
  assert.match(await get("#draft-status"), /失败.*保留草稿/);
  assert.equal(await review(), lines);
  assert.equal(await value("scope"), x);
  assert.equal(await reads(), 2);
  t.diagnostic("412px: inherited group and player edits, undo, cancel and rejected write preserve preview");

  await ev("fixture.fail=false;fixture.hold=true;fixture.failRead=true");
  await click("#draft-submit");
  await yes(true);
  await wait("!!fixture.release");
  assert.ok(await get("#draft-submit", "disabled"));
  assert.deepEqual(await last(3, endpoint), payload);
  await ev("fixture.hold=false;fixture.release()");
  await ready("#draft-read:not([hidden]):enabled");
  assert.match(await get("#draft-status"), /回读失败/);
  assert.ok(await get("#draft-submit", "disabled"));
  assert.equal(await reads(), 3);
  await ev("fixture.failRead=false");
  await click("#draft-read");
  await settled();
  assert.match(await get("#draft-status"), /已保存并回读/);
  assert.equal(await reads(), 4);
  await count(3);
  await redacted();
  t.diagnostic("Double confirmation writes once; read-back failure permits GET-only recovery");

  await call("Emulation.clearDeviceMetricsOverride");
  const loaded = new Promise(resolve => handlers.set("Page.loadEventFired", resolve));
  await call("Page.reload");
  await loaded;
  await ready("#dash-tabs");
  await open();
  assert.ok(await get("#draft-review", "hidden"));
  assert.equal(await value("kind-end"), "off");
  assert.equal(await value("kind-rank"), "off");
  assert.match(await get("#notify-effective"), /22:00 至 次日 8:00/);
  await input("#notify-scope", x);
  assert.equal(await value("kind-end"), "on");
  assert.equal(await value("quiet"), "off");
  await input("#notify-scope", y);
  assert.equal(await value("kind-end"), "");
  assert.match(await get("#notify-effective"), /22:00 至 次日 8:00/);
  await load("A");
  await input("#notify-scope", x);
  assert.equal(await value("kind-end"), "");
  assert.match(await get("#notify-effective"), /23:00 至 次日 8:00/);
  await count(0);
  await redacted();
  t.diagnostic("Reload restores group B and its routed player override, not group A; zero POST");
});


if (require.main === module) test("eight page navigation, request ownership, drafts and offline charts", async t => {
  const {call, evaluate: ev, wait, errors} = await chrome(t);
  const defaults = Object.fromEntries(Object.entries(require("../../_conf_schema.json"))
    .map(([key, spec]) => [key, spec.default]));
  function install(settings) {
    const sid = "76561198000000001";
    const player = {sid, name:"玩家甲", personastate:1, total_minutes:10, group_ids:["A"]};
    const original = bridge.apiGet;
    window.echarts = undefined; // CDN unavailable, keep reports usable
    window.requests = [];
    bridge.apiGet = async (key, params) => {
      requests.push([key,params]);
      if (fixture.holdRead === key) {
        fixture.holdRead = null;
        await new Promise(resolve => {fixture.finishRead = resolve});
      }
      switch(key) {
        case "dashboard/stats":
          return {total_groups:3,total_players:2,today_active_players:1,total_bindings:0,
            online_players:1,players:[player,{sid:"76561198000000002",name:"玩家乙",personastate:0}]};
        case "gantt/data":
          return {players:[{...player,sessions:[{start:10,end:610,gameid:"42",game_name:"Game"+params.days,
            duration_min:10,estimated:true}]}]};
        case "heatmap/data":
          return {groups:[{id:"A",player_count:2}],selected_group:params.group_id,
            players:[player],heatmap_data:{"2026-12-20":10}};
        case "heatmap/player/"+sid:
          return {name:player.name,total_minutes:10,heatmap_daily:{"2026-12-20":10},top_games:[]};
        case "push/settings":
          return {rank_push_hour:8,rank_push_minute:30,rank_push_all:false,
            all_groups:["G10","G2","G1"],rank_push_groups:["G2"],orphan_groups:[]};
        case "qq-official/settings":
          return {qq_menu_enabled:false,qq_menu_commands:[{command:"/steam help",description:"帮助"}]};
        case "settings": return settings;
        case "poll/diagnostics": return {in_progress:false,last:null,next_poll_at:null,wait_seconds:0};
        case "test/steam/keys": return {revision:"a".repeat(24),keys:[],probe_enabled:false,probe_busy:false};
        default: return original(key,params);
      }
    };
    window.q = selector => document.querySelector(selector);
  }
  await ev("("+install+")("+JSON.stringify(defaults)+")");
  const nav = page => ev(`navigateTo('${page}')`);
  for (const width of [375,1024,1440]) {
    await call("Emulation.setDeviceMetricsOverride",{width,height:850,deviceScaleFactor:1,mobile:width<500});
    for (const page of ["groups","push","qqofficial","settings","test","dashboard","gantt","heatmap"]) {
      await nav(page);
      assert.equal(await ev("q('h2')?.innerText"),await ev("q('.nav-item.active span:last-child').textContent"),page);
      assert.equal(await ev("q('#content').scrollWidth-q('#content').clientWidth"),0, page+" "+width);
    }
  }
  await ev("fixture.holdRead='settings';window.late=navigateTo('settings');void 0");
  await nav("groups");
  await ev("fixture.finishRead();late");
  assert.equal(await ev("q('h2').innerText"),"群聊管理");
  await wait("!!q('#joined-groups input')");
  await ev("q('#joined-groups input').click();q('#all-scope').click()");
  assert.equal(await ev("q('#monitor-scope').textContent"),"全部监控玩家");
  assert.equal(await ev("q('#joined-groups input').checked"),true);
  await nav("dashboard");
  assert.match(await ev("q('#content').innerText"),/在线 1 人/);
  await ev("fixture.holdRead='dashboard/rank-image';window.late=loadDashboardCharts();q('[data-p=today]').click()");
  await wait("q('#chart-top-games').innerText.includes('Game1')");
  await ev("fixture.finishRead();late");
  assert.equal(await ev("q('#chart-top-games').innerText.includes('Game7')"),false);
  await ev("q('.dash-pcard').click()");
  await wait("!!q('#heatmap-player-cal')");
  await ev("q('#content button').click()");
  await wait("!!q('#dash-tabs .active')");
  assert.equal(await ev("q('#dash-tabs .active').dataset.p"),"today");
  await ev("navigateTo('heatmap',{period:30,group:'A'})");
  await ev("q('#heatmap-players button').click()");
  await wait("!!q('#heatmap-player-cal')");
  assert.equal(await ev("requests.filter(([k])=>k.startsWith('heatmap/player/')).at(-1)[1].period"),"30");
  await nav("gantt");
  assert.match(await ev("q('#gantt-chart').textContent"),/估算/);
  for (const [page,id] of [["settings","cfg-max_group_size"],["push","push-hour"],["qqofficial","qq-appid"]]) {
    await nav(page);
    await ev(`q('#${id}').value='16';window.leave=navigateTo('dashboard');void 0`);
    assert.equal(await ev("!!q('#page-dialog.show')"),true);
    await ev("resolvePageDialog(false);leave");
    assert.equal(await ev(`q('#${id}').value`),"16");
    await ev("window.leave=navigateTo('dashboard');resolvePageDialog(true);leave");
  }
  await nav("push");
  assert.match(await ev("q('#push-group-list').innerText"),/G1[^0].*G2.*G10/s);
  await ev("q('#push-group-list input').click();window.leave=navigateTo('settings');void 0");
  assert.equal(await ev("!!q('#page-dialog.show')"),true);
  await ev("resolvePageDialog(true);leave");
  assert.equal(await ev("fixture.posts.length"),0);
  assert.equal(await ev("new Set(SO).size===SO.length"),true);
  assert.equal(await ev("q('#cfg-superpower_wordlist').value"),"all_ages");
  assert.equal(await ev("q('#cfg-superpower_custom_words').closest('[data-setting]').hidden"),true);
  await ev("q('#cfg-superpower_wordlist').value='custom';q('#cfg-superpower_wordlist').dispatchEvent(new Event('change',{bubbles:true}))");
  assert.equal(await ev("q('#cfg-superpower_custom_words').closest('[data-setting]').hidden"),false);
  assert.equal(await ev("!!q('#superpower-legacy-box button')"),true);
  assert.match(await ev("q('#superpower-legacy-box').textContent"),/下载旧版词条/);
  assert.equal(await ev("document.querySelectorAll('[data-parts=smart_poll_intervals]').length"),6);
  assert.equal(await ev("document.querySelectorAll('[data-parts=notify_quiet_hours]').length"),2);
  assert.deepEqual(errors,[]);
});

if (require.main === module) test("group controls and write-only settings on mobile", async t => {
  const {call,ev,wait,errors,get,ready,count,fits,click,input,nav,yes,no,last} = await browserControls(t);
  const defaults = Object.fromEntries(Object.entries(require("../../_conf_schema.json"))
    .map(([key,spec]) => [key,spec.default]));
  function install(defaults){
    const read=bridge.apiGet;
    const aliases={}, enabled={A:true};
    bridge.apiGet=async(key,params)=>{
      const result=await read(key,params);
      if(key==="groups")result.graph_revision="a".repeat(64);
      if(key==="groups/names")Object.assign(result,structuredClone({
        group_names:aliases,group_aliases:aliases,group_enabled:enabled
      }));
      if(key==="settings")return {...defaults,image_render_style:"glass",enable_presence_image:true,write_only_fields:["proxy_url","steam_api_key"],
        configured_fields:["proxy_url"],proxy_url:undefined};
      return result;
    };
    bridge.apiPost=async(key,data)=>{
      fixture.posts.push(structuredClone({key,data}));
      if(key==="groups/preferences"){
        if("alias" in data)aliases[data.group_id]=data.alias;
        else enabled[data.group_id]=data.enabled;
      }
      return {ok:true};
    };
  }
  await ev(`(${install})(${JSON.stringify(defaults)})`);
  await call("Emulation.setDeviceMetricsOverride",{width:375,height:812,deviceScaleFactor:1,mobile:true});
  await nav("groups");
  await ready("#joined-groups input");
  await ev("selG('A')");
  await ready("#group-alias");
  await fits("#group-switch","#group-alias");
  await click("#group-alias");
  await input("#page-dialog-input","常用群");
  await yes();
  await wait("!groupCommit.busy && document.body.textContent.includes('常用群')");
  assert.deepEqual(await last(1,"groups/preferences"),{group_id:"A",graph_revision:"a".repeat(64),previous:"",alias:"常用群"});
  await click("#group-switch");
  await no();
  await count(1);
  await click("#group-switch");
  await yes();
  await wait("!groupCommit.busy && document.querySelector('#group-switch')?.textContent==='恢复监控'");
  assert.equal((await last(2,"groups/preferences")).enabled,false);
  await nav("settings");
  await ready("#cfg-proxy_url");
  assert.equal(await get("#cfg-proxy_url","type"),"password");
  assert.equal(await get("#cfg-proxy_url","value"),"");
  assert.equal(await get("#cfg-image_render_style","value"),"glass");
  assert.equal(await get("#cfg-enable_presence_image","checked"),true);
  await ev(`document.querySelector('[data-clear="proxy_url"]').click();void saveSet()`);
  await yes();
  await wait("fixture.posts.length===3");
  assert.deepEqual(await last(3,"settings/update"),{clear_fields:["proxy_url"]});
  assert.deepEqual(errors,[]);
});

if (require.main === module) test("live configuration, private fields and local draft protection", async t => {
  const {ev, wait, errors, ready, get, nav, last} = await browserControls(t);
  const schema = require("../../_conf_schema.json");
  const defaults = Object.fromEntries(Object.entries(schema).map(([k,v]) => [k,v.default]));
  function install(defaults) {
    const original=bridge.apiGet;
    window.shared={...defaults,config_revision:"v1",rank_push_hour:0,rank_push_minute:5,
      configured_fields:["poll_alert_session"],write_only_fields:["poll_alert_session"]};
    bridge.apiGet=async(key,params)=>{
      if(key==="settings/revision")return {config_revision:shared.config_revision};
      if(key==="settings"){
        if(fixture.hold)await new Promise(resolve=>{fixture.release=resolve});
        return structuredClone(shared);
      }
      if(key==="qq-official/settings")return structuredClone(shared);
      if(key==="push/settings")return {...shared,all_groups:["A"],rank_push_groups:["A"],rank_push_all:false};
      if(key==="test/steam/keys")return {};
      return original(key,params);
    };
    bridge.apiPost=async(key,data)=>{
      fixture.posts.push(structuredClone({key,data}));
      if(data.config_revision!==shared.config_revision)return {error:"配置已在别处更改"};
      Object.assign(shared,data,{config_revision:"saved"});
      return {...shared,ok:true};
    };
  }
  await ev(`(${install})(${JSON.stringify(defaults)})`);
  await nav("settings");
  await ready("#cfg-rank-time");
  const special=["steam_group_mapping","rank_push_hour","rank_push_minute",...Object.keys(schema).filter(k=>k.startsWith("qq_"))];
  assert.deepEqual(await ev("Array.from(document.querySelectorAll('[data-setting]'),el=>el.dataset.setting).sort()"),
    Object.keys(schema).filter(k=>!special.includes(k)).sort());
  assert.equal(await get("#cfg-poll_alert_session","type"),"password");
  assert.equal(await get("#cfg-poll_alert_session","value"),"");
  assert.equal(await get("#cfg-rank-time","value"),"00:05");
  await ev(`Object.assign(shared,{config_revision:"v2",rank_push_enabled:false,rank_push_hour:9});
    window.dispatchEvent(new Event("focus"))`);
  await wait("document.querySelector('#cfg-rank-time').value==='09:05'");
  assert.equal(await get("#cfg-rank_push_enabled","checked"),false);
  await ev(`document.querySelector('#cfg-rank-time').value="23:59";
    document.querySelector('#cfg-rank_push_enabled').click();void saveSet()`);
  assert.deepEqual(await last(1,"settings/update"),{config_revision:"v2",rank_push_enabled:true,rank_push_hour:23,rank_push_minute:59});
  await wait("!formBusy");
  await nav("push");
  await ready("#push-enabled");
  assert.equal(await get("#push-hour","valueAsNumber"),23);
  assert.equal(await get("#push-min","valueAsNumber"),59);
  await ev("document.querySelector('#push-enabled').click();void updPush()");
  assert.deepEqual(await last(2,"push/update"),{config_revision:"saved",rank_push_enabled:false});
  await wait("!formBusy");
  await nav("qqofficial");
  await ready("#qq-panel-id");
  await ev(`Object.assign(shared,{config_revision:"v3",qq_menu_panel_id:"<b>panel</b>"});void checkConfig()`);
  await wait("document.querySelector('#qq-panel-id').textContent==='<b>panel</b>'");
  assert.equal(await ev("!!document.querySelector('#qq-panel-id b')"),false);
  await nav("settings");
  await ready("#cfg-rank-time");
  await ev(`fixture.hold=true;Object.assign(shared,{config_revision:"v4",rank_push_hour:13});void checkConfig()`);
  await wait("!!fixture.release");
  await ev(`document.querySelector('#cfg-rank-time').value="10:20";fixture.release()`);
  await wait("document.querySelector('#config-live').textContent.includes('保留未提交')");
  assert.equal(await get("#cfg-rank-time","value"),"10:20");
  await ev("void saveSet()");
  assert.equal((await last(3,"settings/update")).config_revision,"v3");
  await wait("!formBusy");
  assert.equal(await get("#cfg-rank-time","value"),"10:20");
  assert.equal(await ev("shared.rank_push_hour"),13);
  assert.deepEqual(errors,[]);
});
