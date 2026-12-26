"""Read-only group membership for commands, rankings and the WebUI."""


class MonitorGroups:
    """Index each relationship once per query, never registering a poll target."""

    def __init__(self, plugin):
        # members[gid][sid] is True for a push-only relationship. Keep direct
        # members first and preserve explicitly registered empty groups.
        self.members = {}
        self.primary = {}
        self.states = {}
        groups = getattr(plugin, "group_steam_ids", {}) or {}
        states = getattr(plugin, "group_last_states", {}) or {}
        for gid, ids in list(groups.items()):
            direct = self.members.setdefault(str(gid), {})
            current = states.get(gid, {})
            for raw_sid in list(ids):
                sid = str(raw_sid)
                direct[sid] = False
                if sid not in self.primary:
                    self.primary[sid] = str(gid)
                    state = current.get(sid)
                    if state is not None:
                        self.states[sid] = state

        routes = getattr(plugin, "push_groups", {}) or {}
        for sid, targets in list(routes.items()):
            for gid in list(targets):
                self.members.setdefault(str(gid), {}).setdefault(str(sid), True)

    def steam_ids_for_group(self, group_id):
        members = self.members.get(str(group_id), {})
        direct = [sid for sid, pushed in members.items() if not pushed]
        push = [sid for sid, pushed in members.items() if pushed]
        return direct, push, list(members)

    def allowed_sids(self, group_id=None):
        if group_id:
            return set(self.members.get(str(group_id), ()))
        return {sid for members in self.members.values() for sid in members}
