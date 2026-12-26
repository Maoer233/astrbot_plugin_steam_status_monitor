"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const {create, apply, undo, details, request} = require("../../pages/steam-monitor/group-draft.js");

// Same relationship graph as G2-G5 in docs/design/group-management-draft.md.
const x = "76561198000000001", y = "76561198000000002";
const A = "101", B = "102", C = "103";
const joined = (id, platform = "bot") => ({id, platform, session: platform + ":GroupMessage:0_" + id});
const D = joined("104"), E = joined("105");
const directory = [joined(C), D, E];
const player = (primary, ...routes) => ({primary, routes: new Set(routes)});
const players = new Map([[x, player(A, B)], [y, player(B, C)]]);
const action = (sid, type, group, keepOld) => ({sid, type, group, keepOld});
const batch = (draft, ...actions) => apply(draft, players, actions);
const stage = (...actions) => batch(create(), ...actions);
const build = draft => request(draft, players, directory);

test("preview: retained routes are not additions and keeping the old primary is reversible", () => {
  const added = stage(action(x, "add", D));
  const [row] = details(added);
  assert.deepEqual([row.primary, row.routes, row.added, row.effect], [A, [B], [D], "unchanged"]);
  assert.deepEqual(row.after, {primary: A, routes: [B, D.id], candidates: []});
  assert.deepEqual(build(added), {path: "/api/groups/edit-routes", payload: {
    owners: {[x]: A}, edits: {[D.id]: {enabled: true, platform: "bot", add_only: [x]}},
  }});

  const switched = batch(added, action(x, "promote", B, false));
  const kept = batch(switched, action(x, "keep", undefined, true));
  for (const [draft, keep] of [[switched, false], [kept, true]]) {
    const [item] = details(draft);
    const {payload} = build(draft);
    assert.deepEqual([item.effect, item.preferred, item.keepOld], ["switch", B, keep]);
    assert.deepEqual(item.after, {primary: B, routes: keep ? [D.id, A] : [D.id], candidates: []});
    assert.deepEqual(payload.snapshot, {[x]: {primary: A, routes: [B]}});
    assert.deepEqual(payload.preferred, {[x]: B});
    assert.deepEqual(payload.keep_old_by_player, {[x]: keep});
    assert.deepEqual(payload.additions, {[D.id]: {platform: "bot", players: [x]}});
  }
  assert.deepEqual(details(undo(kept)), details(switched));
  assert.deepEqual(build(undo(switched)), build(added));
});

test("preview: a sole new successor stays automatic even alongside a full stop", () => {
  const stopped = stage(action(x, "stop"), action(y, "stop"));
  const mixed = batch(stopped, action(x, "add", D));
  const [auto, stop] = details(mixed);
  assert.deepEqual([auto.sid, auto.effect, auto.removed, auto.added, auto.preferred],
    [x, "auto", [A, B], [D], null]);
  assert.deepEqual([stop.sid, stop.effect, stop.removed, stop.keepOld], [y, "stop", [B, C], null]);
  assert.deepEqual(auto.after, {primary: null, routes: [], candidates: [D.id]});
  assert.deepEqual(stop.after, {primary: null, routes: [], candidates: []});
  const {path, payload} = build(mixed);
  assert.equal(path, "/api/groups/change-batch");
  assert.equal(payload.preferred, undefined);
  assert.deepEqual(payload.per_player, {[x]: [A, B], [y]: [B, C]});
  assert.deepEqual(payload.keep_old_by_player, {[x]: false});
  assert.deepEqual(payload.additions, {[D.id]: {platform: "bot", players: [x]}});
  assert.deepEqual(details(undo(mixed)).map(row => row.effect), ["stop", "stop"]);
});

test("preview: automatic candidates exclude removed routes and the retained old primary", () => {
  const live = new Map([[x, player(A, B, C)]]);
  const draft = apply(create(), live, [
    action(x, "remove", A), action(x, "remove", B), action(x, "add", D),
    action(x, "keep", undefined, true),
  ]);
  const [item] = details(draft);
  const expected = {primary: null, routes: [A], candidates: [C, D.id]};
  assert.deepEqual(item.after, expected);
  const original = request(draft, live, directory);
  assert.equal(original.payload.preferred, undefined);
  assert.deepEqual(original.payload.snapshot, {[x]: {primary: A, routes: [B, C]}});

  // Mutating a rendered preview must not change the snapshot, wire payload or undo history.
  item.after.candidates.pop();
  item.after.routes.push(E.id);
  assert.deepEqual(item.routes, [B, C]);
  const chosen = apply(draft, live, [action(x, "promote", C)]);
  assert.deepEqual(details(chosen)[0].after, {primary: C, routes: [D.id, A], candidates: []});
  const restored = undo(chosen);
  assert.deepEqual(details(restored)[0].after, expected);
  assert.deepEqual(request(restored, live, directory), original);
});

test("G2: fill, remove and restore half selection, excluding primary owners", () => {
  const filled = stage(action(x, "fill", joined(C)), action(y, "fill", joined(C)),
    action(y, "fill", joined(B)), action(y, "unshare", B));
  assert.deepEqual(build(filled), {path: "/api/groups/edit-routes", payload: {
    owners: {[x]: A}, edits: {[C]: {enabled: true, platform: "bot", add_only: [x]}},
  }});
  const removed = batch(filled, action(x, "unshare", C), action(y, "unshare", C));
  const {payload} = build(removed);
  assert.deepEqual(payload.per_player, {[y]: [C]});
  assert.deepEqual(payload.steamids, [y]);
  assert.equal(build(batch(removed, action(x, "restore", C), action(y, "restore", C))), null);
});

test("G3: per-player overrides retract only automatic additions, not manual ones", () => {
  const start = stage(action(x, "add", D));
  const bulk = batch(start, action(x, "promote", D), action(y, "promote", D));
  const changed = batch(bulk, action(x, "promote", E), action(y, "promote", C, false));
  assert.deepEqual(details(changed).map(r => r.autoAdded), [E.id, null]);
  assert.deepEqual(details(changed).map(r => r.after), [
    {primary: E.id, routes: [B, D.id, A], candidates: []},
    {primary: C, routes: [], candidates: []},
  ]);
  const {path, payload} = build(changed);
  assert.equal(path, "/api/groups/change-batch");
  assert.deepEqual(payload.additions, {
    [D.id]: {platform: "bot", players: [x]}, [E.id]: {platform: "bot", players: [x]},
  });
  assert.deepEqual(payload.group_ids, []);
  assert.deepEqual(payload.preferred, {[x]: E.id, [y]: C});
  assert.deepEqual(payload.keep_old_by_player, {[x]: true, [y]: false});
  assert.deepEqual(build(undo(changed)), build(bulk));
  assert.deepEqual(build(undo(bulk)), build(start));
  assert.equal(build(undo(start)), null);
});

test("G4: hidden edits survive a changed selection and directory refresh in one mixed request", () => {
  const selected = new Set([x]);
  const first = apply(create(), players, Array.from(selected, id => action(id, "fill", D)));
  const mixed = batch(first, action(x, "fill", D), action(x, "remove", B), action(x, "promote", D));
  selected.clear();
  selected.add(y);
  const all = apply(mixed, players, Array.from(selected, id => action(id, "add", E)));
  assert.deepEqual(details(all).map(r => r.after), [
    {primary: D.id, routes: [A], candidates: []},
    {primary: B, routes: [C, E.id], candidates: []},
  ]);
  const refreshed = new Map([[y, player(B, C)], [x, player(A, B)]]);
  assert.deepEqual(request(all, refreshed, [E, {...D, name: "renamed"}]), {
    path: "/api/groups/change-batch", payload: {
      group_ids: [B], steamids: [x, y], role: "all",
      per_player: {[x]: [B], [y]: []},
      snapshot: {[x]: {primary: A, routes: [B]}, [y]: {primary: B, routes: [C]}},
      additions: {[D.id]: {platform: "bot", players: [x]}, [E.id]: {platform: "bot", players: [y]}},
      preferred: {[x]: D.id}, keep_old_by_player: {[x]: true},
    },
  });
  assert.deepEqual(build(batch(all, action(y, "reset"))), build(mixed));
});

test("G5: empty net change sends nothing and duplicate edits do not consume undo", () => {
  const empty = create();
  assert.equal(undo(empty), empty);
  assert.equal(batch(empty, action(x, "remove", D), action(y, "promote", B)), empty);
  const draft = batch(empty, action(x, "add", D), action(y, "remove", C));
  assert.equal(batch(draft, action(x, "add", D), action(y, "remove", C)), draft);
  assert.equal(build(batch(draft, action(x, "remove", D), action(y, "add", C))), null);
  assert.equal(build(undo(draft)), null);
});

test("G5: existing successor, explicit removal and auto promotion use delete-batch", () => {
  const promoted = stage(action(x, "remove", B), action(x, "promote", B));
  assert.deepEqual(build(promoted), {path: "/api/groups/delete-batch", payload: {
    group_ids: [], steamids: [x], per_player: {[x]: []}, role: "all",
    snapshot: {[x]: {primary: A, routes: [B]}}, preferred: {[x]: B},
    keep_old_by_player: {[x]: true},
  }});
  assert.equal(build(batch(promoted, action(x, "promote", A))), null);
  const auto = batch(promoted, action(x, "remove", A), action(x, "automatic"));
  assert.equal(details(auto)[0].effect, "auto");
  assert.deepEqual(details(auto)[0].after, {primary: null, routes: [], candidates: [B]});
  assert.deepEqual(build(auto).payload.keep_old_by_player, {[x]: false});
  const keep = batch(auto, action(x, "keep", undefined, true));
  assert.deepEqual(build(keep).payload.keep_old_by_player, {[x]: true});
  assert.equal(build(keep).payload.preferred, undefined);
  assert.deepEqual(build(keep).payload.per_player, {[x]: [A]});
  assert.equal(build(batch(keep, action(x, "promote", A))), null);
});

test("G5: removing last relation differs from automatic promotion to a new route", () => {
  const stopping = stage(action(y, "remove", B), action(y, "remove", C));
  assert.equal(details(stopping)[0].effect, "stop");
  assert.equal(build(stopping).payload.keep_old_by_player, undefined);
  const survives = batch(stopping, action(y, "add", E));
  assert.equal(details(survives)[0].effect, "auto");
  assert.equal(build(survives).path, "/api/groups/change-batch");
  assert.deepEqual(build(survives).payload.keep_old_by_player, {[y]: false});
  assert.deepEqual(build(batch(survives, action(y, "stop"))), build(stopping));
});

test("fill respects removals; manual additions pin a formerly automatic target", () => {
  const removed = stage(action(x, "remove", B));
  assert.equal(batch(removed, action(x, "fill", joined(B))), removed);
  const switched = batch(removed, action(x, "promote", D));
  assert.equal(batch(switched, action(x, "fill", D)), switched);
  const manual = batch(switched, action(x, "add", D));
  assert.equal(details(manual)[0].autoAdded, null);
  assert.deepEqual(build(batch(manual, action(x, "restore", D))), build(removed));
  assert.deepEqual(build(batch(switched, action(x, "remove", D))), build(removed));
  assert.deepEqual(build(batch(manual, action(x, "automatic"))).payload.additions,
    {[D.id]: {platform: "bot", players: [x]}});
});

test("combined edits group sparse additions and removals by exact player pairs", () => {
  const draft = stage(action(x, "add", D), action(y, "add", D), action(y, "add", E),
    action(x, "remove", B), action(y, "remove", C));
  const {payload} = build(draft);
  assert.deepEqual(payload.per_player, {[x]: [B], [y]: [C]});
  assert.deepEqual(payload.group_ids, [B, C]);
  assert.deepEqual(payload.additions[D.id].players, [x, y]);
  assert.deepEqual(payload.additions[E.id].players, [y]);
  assert.equal(payload.preferred, undefined);
  assert.equal(payload.keep_old_by_player, undefined);
});

test("no aliasing of view, preview or request data; stale edits require review", () => {
  const live = new Map([[x, player(A, B)]]);
  const target = {...D};
  const draft = apply(create(), live, [action(x, "add", target)]);
  const original = build(draft);
  target.session = "changed";
  details(draft)[0].added[0].platform = "other";
  build(draft).payload.edits[D.id].add_only.pop();
  live.get(x).routes.add(C);
  assert.throws(() => request(draft, live, directory), /关系已变化/);
  assert.throws(() => apply(draft, live, [action(x, "remove", B)]), /关系已变化/);
  assert.throws(() => request(draft, new Map(), directory), /关系已变化/);
  assert.deepEqual(build(draft), original);
  assert.equal(build(apply(draft, new Map(), [action(x, "reset")])), null);
});

test("stale or conflicting sessions cannot silently redirect a pending relation", () => {
  const other = joined(D.id, "other");
  const draft = stage(action(x, "promote", D));
  assert.throws(() => batch(draft, action(x, "add", other)), /不同会话/);
  assert.throws(() => request(draft, players, [{...D, conflict: true}]), /会话已变化/);
  assert.throws(() => request(draft, players, [{...D, session: "changed"}]), /会话已变化/);
  const conflict = batch(draft, action(y, "add", other));
  assert.throws(() => request(conflict, players, [D, other]), /不同会话/);
  assert.deepEqual(build(undo(conflict)), build(draft));
});

test("an invalid action rejects a whole edit without touching the previous state", () => {
  const draft = stage(action(x, "promote", B));
  const before = build(draft);
  assert.throws(() => batch(draft, action(x, "remove", B), action(y, "add", D.id)), /缺少会话/);
  assert.throws(() => batch(draft, action(y, "promote", E, "false")), /策略无效/);
  assert.throws(() => batch(draft, action(x, "promote", {...E, conflict: true})), /会话冲突/);
  assert.deepEqual(build(draft), before);
});

test("explicit session stays pinned even when promoting an existing route", () => {
  const chosen = stage(action(y, "promote", joined(C)));
  assert.equal(batch(chosen, action(y, "promote", C)), chosen);
  assert.throws(() => request(chosen, players, [joined(C, "other")]), /会话已变化/);
  assert.throws(() => request(chosen, players, [{...joined(C), conflict: true}]), /会话已变化/);
  assert.deepEqual(build(chosen).payload.preferred, {[y]: C});
  const offline = stage(action(y, "promote", C));
  assert.deepEqual(request(offline, players, []), build(chosen));
});

test("promote an already staged manual destination by ID without a duplicate addition", () => {
  const draft = stage(action(x, "add", D), action(x, "promote", D.id));
  assert.deepEqual(build(draft).payload.additions, {[D.id]: {platform: "bot", players: [x]}});
  assert.deepEqual(build(draft).payload.preferred, {[x]: D.id});
  assert.throws(() => request(draft, players, [joined(D.id, "other")]), /会话已变化/);
});


test("undo retains at most 50 steps including reversible route edits",()=>{
  let state=create();
  for(let i=0;i<120;i++)state=batch(state,action(x,i%2?"remove":"add",D));
  assert.equal(state.history.length,50);
  assert.equal(details(undo(state))[0].added[0].id,D.id);
});
