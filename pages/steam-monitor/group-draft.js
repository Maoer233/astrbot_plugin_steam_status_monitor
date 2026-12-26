// Group relationship and notification edits. No DOM, storage or requests. Keep the returned
// state outside renderGroups; pass the full monitorPlayerIndex, never a filtered list.
const GroupDraft = (() => {
  "use strict";

  const create = () => ({rows: new Map(), history: []});

  function snapshot(player) {
    if (!player?.primary) throw new Error("玩家缺少主监控，请刷新核对");
    return {
      primary: player.primary, routes: new Set(player.routes),
      manual: new Map(), removed: new Set(), target: null, keepOld: null,
    };
  }

  function checkSnapshot(row, player) {
    const routes = new Set(player?.routes);
    if (row.primary !== player?.primary || row.routes.size !== routes.size ||
        [...row.routes].some(id => !routes.has(id))) {
      throw new Error("玩家监控关系已变化，请核对草稿");
    }
  }

  const sameSession = (a, b) => a.id === b.id &&
    a.platform === b.platform && a.session === b.session;

  // Existing routes can be promoted without a directory on unsupported platforms.
  // New destinations must come from the joined directory, not a bare group ID.
  function destination(group, row) {
    const {id, platform, session, conflict} = group;
    if (conflict || !platform || !session) throw new Error("目标群不可用或缺少会话");
    const previous = row.manual.get(id) || (row.target?.id === id && row.target);
    if (previous?.session && !sameSession(previous, group)) throw new Error("同一群号选择了不同会话");
    return {id, platform, session};
  }

  function edit(row, action) {
    const {type, group, keepOld} = action;
    const id = typeof group === "string" ? group : group?.id;
    if (keepOld !== undefined && typeof keepOld !== "boolean") {
      throw new Error("原主群保留策略无效");
    }
    if (type === "stop") {
      row.manual.clear();
      row.removed = new Set([row.primary, ...row.routes]);
      row.target = row.keepOld = null;
      return;
    }
    if (type === "automatic") {
      row.target = row.keepOld = null;
      return;
    }
    if (type === "keep") {
      if (keepOld === undefined || (!row.target && !row.removed.has(row.primary))) {
        throw new Error("请先选择或移除主监控群");
      }
      row.keepOld = keepOld;
      return;
    }
    if (typeof id !== "string" || !id.trim()) throw new Error("请选择目标群");
    const primary = id === row.primary;
    if (group.conflict && ["fill", "add", "promote"].includes(type)) {
      throw new Error("目标群会话冲突");
    }
    switch (type) {
      case "fill": // Bulk fill must not override explicit removals or pin an automatic addition.
        if (row.removed.has(id)) return;
        if (row.target?.id === id) {
          if (!row.routes.has(id)) destination(group, row);
          return;
        }
        // fall through
      case "add":
        if (primary) return;
        if (row.routes.has(id)) row.removed.delete(id);
        else row.manual.set(id, destination(group, row));
        return;
      case "promote":
        row.removed.delete(id);
        if (primary) {
          row.target = row.keepOld = null;
          return;
        }
        // A bare ID may refer to an existing route or a previously staged
        // destination. Preserve any explicit platform selection across redraws.
        if (typeof group === "string" && row.manual.has(id)) row.target = row.manual.get(id);
        else if (row.routes.has(id) && !group.session && !group.platform) {
          if (row.target?.id !== id) row.target = {id};
        }
        else row.target = destination(group, row);
        if (keepOld !== undefined) row.keepOld = keepOld;
        return;
      case "unshare": // Distribution-only bulk control protects the primary.
        if (primary || row.target?.id === id) return;
        // fall through
      case "remove":
      case "restore":
        row.manual.delete(id);
        if (row.target?.id === id) row.target = row.keepOld = null;
        if (primary && (type === "restore" || !row.removed.has(id))) row.keepOld = null;
        if (type === "restore") row.removed.delete(id);
        else if (primary || row.routes.has(id)) row.removed.add(id);
        return;
      default:
        throw new Error("未知监控关系操作");
    }
  }

  // A single projection drives previews, counts and the wire payload. Never
  // guess an automatic successor: capacity and live membership are server state.
  function detail(sid, row) {
    const {primary, routes, manual, removed, target} = row;
    const added = [...manual.values()].map(g => ({...g}));
    const autoAdded = target && !routes.has(target.id) && !manual.has(target.id);
    if (autoAdded) added.push({...target});
    const beforeRoutes = [...routes];
    const remaining = beforeRoutes.filter(id => id !== primary && id !== target?.id && !removed.has(id));
    for (const {id} of added) {
      if (id !== target?.id) remaining.push(id);
    }
    const effect = target ? "switch" : !removed.has(primary) ? "unchanged" :
      remaining.length ? "auto" : "stop";
    const keepOld = effect === "switch" || effect === "auto" ? row.keepOld ?? !removed.has(primary) : null;
    // In auto mode one candidate will become primary. Only show guaranteed
    // distribution routes separately; the old primary is never a candidate.
    const after = {
      primary: target?.id ?? (effect === "unchanged" ? primary : null),
      routes: effect === "auto" ? [] : remaining,
      candidates: effect === "auto" ? remaining : [],
    };
    if (keepOld) after.routes.push(primary);
    return {
      sid, primary, routes: beforeRoutes, after, added, removed: [...removed],
      preferred: target?.id ?? null, preferredSession: target?.session ?? null,
      autoAdded: autoAdded ? target.id : null, effect, keepOld,
    };
  }

  const details = state => Array.from(state.rows, ([sid, row]) => detail(sid, row));

  // One call = one undo unit. Copy only touched players, never the view's Sets.
  function apply(state, players, actions) {
    const rows = new Map(state.rows);
    const touched = new Set();
    for (const action of actions) {
      const {sid} = action;
      if (typeof sid !== "string" || !sid) throw new Error("请选择玩家");
      touched.add(sid);
      if (action.type === "reset") {
        rows.delete(sid); // also allows dropping an obsolete player after refresh
        continue;
      }
      let row = rows.get(sid);
      if (!row) {
        row = snapshot(players.get(sid));
        rows.set(sid, row);
      } else if (row === state.rows.get(sid)) {
        checkSnapshot(row, players.get(sid));
        row = {...row, manual: new Map(row.manual), removed: new Set(row.removed)};
        rows.set(sid, row);
      }
      edit(row, action);
    }
    let changed = false;
    for (const sid of touched) {
      const row = rows.get(sid);
      const old = state.rows.get(sid);
      if (row && !row.manual.size && !row.removed.size && !row.target) rows.delete(sid);
      const next = rows.get(sid);
      if (!next) {
        if (old) changed = true;
        continue;
      }
      const preview = detail(sid, next);
      if (preview.keepOld === null) next.keepOld = null;
      if (!old || JSON.stringify(detail(sid, old)) !== JSON.stringify(preview)) changed = true;
    }
    return changed ? {rows, history: [...state.history.slice(-49), state.rows]} : state;
  }

  function undo(state) {
    if (!state.history.length) return state;
    return {rows: state.history[state.history.length - 1], history: state.history.slice(0, -1)};
  }

  function request(state, players, directory = []) {
    if (!state.rows.size) return null;
    const sessions = new Map(directory.filter(g => !g.conflict).map(g => [g.session, g]));
    const selected = new Map();
    function checkGroup(group) {
      const current = sessions.get(group.session);
      if (!current || !sameSession(current, group)) throw new Error("群聊会话已变化，请核对草稿");
      const previous = selected.get(group.id);
      if (previous && !sameSession(previous, group)) throw new Error("同一群号选择了不同会话");
      selected.set(group.id, group);
    }
    for (const [sid, row] of state.rows) {
      checkSnapshot(row, players.get(sid));
      if (row.target?.session && row.routes.has(row.target.id)) checkGroup(row.target);
    }
    const entries = details(state);
    const additions = new Map();
    const removals = new Set();
    const preferred = new Map();
    const policies = new Map();
    for (const item of entries) {
      const {sid, added, removed, keepOld} = item;
      for (const group of added) {
        checkGroup(group);
        const pending = additions.get(group.id);
        if (!pending) additions.set(group.id, {group, players: [sid]});
        else pending.players.push(sid);
      }
      for (const id of removed) removals.add(id);
      if (item.preferred) preferred.set(sid, item.preferred);
      if (keepOld !== null) policies.set(sid, keepOld);
    }

    const byPlayer = project => Object.fromEntries(entries.map(row => [row.sid, project(row)]));
    const byGroup = project => Object.fromEntries(Array.from(additions,
      ([id, {group, players}]) => [id, project(group.platform, players)]));
    if (!removals.size && !preferred.size) {
      return {path: "/api/groups/edit-routes", payload: {
        owners: byPlayer(row => row.primary),
        edits: byGroup((platform, ids) => ({enabled: true, platform, add_only: ids})),
      }};
    }

    const payload = {
      steamids: entries.map(row => row.sid), group_ids: [...removals], role: "all",
      snapshot: byPlayer(({primary, routes}) => ({primary, routes})),
      per_player: byPlayer(row => row.removed),
    };
    if (preferred.size) payload.preferred = Object.fromEntries(preferred);
    if (policies.size) payload.keep_old_by_player = Object.fromEntries(policies);
    if (additions.size) {
      payload.additions = byGroup((platform, ids) => ({platform, players: ids}));
      return {path: "/api/groups/change-batch", payload};
    }
    return {path: "/api/groups/delete-batch", payload};
  }

  // Notification drafts replace the visible preferences of one recipient.
  // They share the page's independent-batch confirmation and submission lock.
  const kinds = {
    start: "开始游戏", end: "结束游戏", online: "上线", offline: "下线",
    network: "网络波动", owned: "游戏库新增", achievement: "成就", rank: "自动榜单",
  };
  const notificationPath = "/api/groups/notifications";

  function notificationView(data, gid) {
    const object = value => value && typeof value === "object" && !Array.isArray(value);
    const pair = value => typeof value === "string" && /^(?:[0-9]|1[0-9]|2[0-3]),(?:[0-9]|1[0-9]|2[0-3])$/.test(value);
    function valid(layer, player = false) {
      return object(layer) && Object.keys(layer).every(key => {
        if (key === "notify_quiet_hours") return pair(layer[key]);
        if (key === "types") return object(layer.types) && Object.entries(layer.types).every(
          ([kind, value]) => Object.hasOwn(kinds, kind) && !(player && kind === "rank") && typeof value === "boolean"
        );
        return !player && key === "players" && object(layer.players) &&
          Object.entries(layer.players).every(([sid, prefs]) => members.has(sid) && valid(prefs, true));
      });
    }
    const members = new Set(Array.isArray(data?.players) ? data.players : []);
    if (data?.group_id !== gid || data.error || data.ok === false || data.status === "error" ||
        !Array.isArray(data.players) || members.size !== data.players.length ||
        data.players.some(sid => typeof sid !== "string" || !/^[0-9]{17}$/.test(sid)) ||
        typeof data.readonly !== "boolean" || typeof data.rank_subscribed !== "boolean" ||
        typeof data.revision !== "string" || !data.revision.trim() ||
        !Object.keys(kinds).every(kind => typeof data.defaults?.types?.[kind] === "boolean") ||
        !(data.defaults.notify_quiet_hours === null || pair(data.defaults.notify_quiet_hours)) ||
        !valid(data.settings)) throw new Error("通知偏好数据不完整");
    return data;
  }

  function notificationDiff(before, after) {
    const changes = [];
    const describe = value => value === undefined ? "继承" : typeof value === "boolean"
      ? (value ? "开启" : "关闭") : quietLabel(value);
    function compare(sid, a = {}, b = {}) {
      const fields = [["静默", a.notify_quiet_hours, b.notify_quiet_hours]];
      for (const [kind, label] of Object.entries(kinds)) fields.push([label, a.types?.[kind], b.types?.[kind]]);
      const edits = fields.filter(([, old, next]) => old !== next)
        .map(([label, old, next]) => label + "：" + describe(old) + " → " + describe(next));
      if (edits.length) changes.push({sid, text: edits.join("；")});
    }
    compare("", before, after);
    const ids = new Set([...Object.keys(before.players || {}), ...Object.keys(after.players || {})]);
    for (const sid of ids) compare(sid, before.players?.[sid], after.players?.[sid]);
    return changes;
  }

  function quietLabel(pair) {
    if (!pair) return "不静默";
    const [start, end] = pair.split(",").map(Number);
    if (start === end) return "不静默";
    return start + ":00 至 " + (end < start ? "次日 " : "") + end + ":00";
  }

  function notificationEdit(settings, sid, field, value) {
    const source = sid ? settings.players?.[sid] : settings;
    const layer = {...source};
    if (field === "reset") {
      delete layer.notify_quiet_hours;
      delete layer.types;
    } else if (field === "quiet") {
      if (value === undefined) delete layer.notify_quiet_hours;
      else layer.notify_quiet_hours = value;
    } else {
      if (!Object.hasOwn(kinds, field) || (sid && field === "rank")) throw new Error("无效播报类型");
      const types = {...layer.types};
      if (value === undefined) delete types[field];
      else types[field] = value;
      if (Object.keys(types).length) layer.types = types;
      else delete layer.types;
    }
    if (!sid) return layer;
    const next = {...settings, players: {...settings.players}};
    if (Object.keys(layer).length) next.players[sid] = layer;
    else delete next.players[sid];
    if (!Object.keys(next.players).length) delete next.players;
    return next;
  }

  const notifications = {kinds, path: notificationPath, view: notificationView,
    diff: notificationDiff, edit: notificationEdit, quietLabel};
  return {create, apply, undo, details, request, notifications};
})();

if (typeof module !== "undefined" && module.exports) module.exports = GroupDraft;
