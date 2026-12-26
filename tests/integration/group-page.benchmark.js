"use strict";

// node tests/integration/group-page.benchmark.js <absolute-path-to-chrome>
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {chrome} = require("./group-page.browser.js");

// Serialized into the offline SDK. One primary and two routes per player;
// checking all players exercises the full N x N candidate matrix.
function largeDirectory(f, groups, directory, alpha, beta, push) {
  f.populate = (size,fanout) => {
    for (const key of Object.keys(groups)) delete groups[key];
    directory.length = 0;
    const group = i => String(10000 + i % size);
    const tag = i => String(i).padStart(4, "0");
    for (let i = 0; i < size; i++) {
      const id = group(i);
      groups[id] = [];
      directory.push({id, name: "Team" + tag(i), platform: "bot", session: "bot:GroupMessage:0_" + id});
    }
    for (let i = 0; i < size; i++) {
      const name = "Player" + tag(i);
      const p = {sid: String(76561198000000001n + BigInt(i)), name, steam_name: name};
      groups[group(i)].push(p);
      for(let j=1;j<=fanout;j++)groups[group(i+j)].push(push(p));
    }
    // Generate the compact wire representation outside the measured render.
    const players={},links={};
    for(const [gid,rows] of Object.entries(groups)){
      links[gid]=rows.map(({is_push_group,...player})=>{
        players[player.sid]=player;
        return [player.sid,!!is_push_group];
      });
    }
    f.compact={format:"groups-v1",graph_revision:"a".repeat(64),players,groups:links};
  };
}

// Run in the page, not across a timed CDP round trip. Include layout, not paint.
// Count list-row identity changes and DOM elements outside the timing window.
async function sample(size,fanout) {
  await navigateTo("dashboard");
  fixture.populate(size,fanout);
  const content = document.getElementById("content");
  const byId = id => document.getElementById(id);
  const frame = () => new Promise(resolve => requestAnimationFrame(resolve));
  const lists = ["joined-groups", "monitor-players", "route-list"];
  const rows = () => lists.flatMap(id => Array.from(byId(id)?.children || []));
  const results = {};
  const search = (id, query) => {
    const field = byId(id);
    field.value = query;
    field.dispatchEvent(new Event("input", {bubbles: true}));
  };
  async function measure(name, action, ready) {
    await frame();
    const previous = new Set(rows());
    const offset = fixture.reads.length;
    const start = performance.now();
    await action();
    while (!ready()) {
      if (performance.now() - start > 2000) throw Error(name + ": results not ready");
      await frame();
    }
    void content.offsetHeight;
    const ms = performance.now() - start;
    const reads = {};
    for (const key of fixture.reads.slice(offset)) {
      const endpoint = key.startsWith("players/avatar/") ? "avatar" : key;
      reads[endpoint] = (reads[endpoint] || 0) + 1;
    }
    results[name] = {
      ms, elements: content.querySelectorAll("*").length,
      newRows: rows().filter(row => !previous.has(row)).length,
      requests: fixture.reads.length - offset, reads,
    };
  }
  const matches = n => "匹配 " + n + " / " + size;
  const selected = "已选 " + size;
  await measure("open", () => navigateTo("groups"), () =>
    byId("joined-status")?.textContent.includes(matches(size)) &&
    byId("player-count").textContent.includes(matches(size)));
  if (byId("monitor-players").childElementCount !== Math.min(size,150))
    throw Error("Player DOM exceeds page budget");
  if(results.open.reads.avatar>24||byId("group-list").childElementCount>150)
    throw Error("Group detail row or avatar request budget exceeded");
  await measure("candidates", () => byId("check-players").click(), () =>
    byId("player-count").textContent.includes(selected) && !!byId("route-list").firstElementChild);
  if(lists.some(id=>byId(id).childElementCount>150))throw Error("List DOM exceeds page budget");
  if(size>150){
    for(const prefix of ["joined","routes","monitor"])byId(prefix+"-next").click();
    if(lists.some(id=>byId(id).childElementCount!==Math.min(150,size-150)))throw Error("Page navigation");
  }
  await measure("groups", () => search("group-search", "Team000"), () =>
    byId("joined-status").textContent.includes(matches(10)));
  await measure("players", () => search("monitor-search", "Player000"), () =>
    byId("player-count").textContent.includes(matches(10)));
  await measure("routes", () => search("route-search", "Team000"), () =>
    byId("route-list").childElementCount === 10 &&
    Array.from(byId("route-list").children).every(row => row.textContent.includes("Team000")));

  if (!byId("player-count").textContent.includes(selected + "（搜索隐藏 " + (size - 10) + "）") ||
      !byId("edit-scope").textContent.includes(size + " 人") ||
      lists.some(id => byId(id).childElementCount !== 10) ||
      !byId("route-list").querySelector("input:indeterminate") ||
      fixture.posts.length || fixture.unexpected.length) {
    throw Error("Search, selection, mixed routes or read-only fixture invariant failed");
  }
  return results;
}

test("offline group list baseline", {timeout: 90000}, async t => {
  const {call, evaluate, errors} = await chrome(t, largeDirectory);
  await call("Emulation.setDeviceMetricsOverride", {
    width: 1440, height: 1000, deviceScaleFactor: 1, mobile: false,
  });
  for (const [size,fanout] of [[100,2],[300,2],[1000,2],[300,100]]) {
    const run = () => evaluate("(" + sample.toString() + ")(" + size + "," + fanout + ")");
    await run(); // warm up each size separately
    const runs = [];
    for (let i = 0; i < 5; i++) runs.push(await run());
    assert.deepEqual(errors, []);
    for (const name of Object.keys(runs[0])) {
      const times = runs.map(result => Math.round(result[name].ms * 10) / 10);
      const counts = runs.map(result => {
        const {ms, ...metrics} = result[name];
        return metrics;
      });
      for (const metrics of counts) assert.deepEqual(metrics, counts[0], name + ": unstable counts");
      t.diagnostic(JSON.stringify({size, fanout, name, medianMs: times.toSorted((a, b) => a - b)[2],
        times, ...counts[0]}));
    }
  }
});
