from astrbot.api.star import Star, Context
from ..shared.logging import logger
from astrbot.api.event import filter, AstrMessageEvent
import time
import asyncio
import json
from ..application.services.monitor_admin import MonitorAdminService
from ..application.services.monitor_control import MonitorControlService
from ..application.services.ranking import RankingService
from ..application.services.price_candidates import PriceCandidateCache
from ..application.services.price_query import PriceQueryService
from ..application.services.player_status_view import PlayerStatusViewService
from ..application.services.rank_view import RankViewService
from ..application.services.achievement_monitor import AchievementMonitor
from ..application.services.achievement_tracking import AchievementTrackingMixin
from ..application.services.notification_tracking import NotificationTrackingMixin
from ..application.services.owned_games import OwnedGamesService
from ..application.services.session_quit import SessionQuitMixin
from ..application.services.status_change_tracking import StatusChangeTrackingMixin
from ..application.services.polling_tracking import PollingTrackingMixin
from ..domain.monitoring import MonitorStateStore, StateBackedMonitorMixin
from ..presentation.commands import achievement_admin, monitor, ops, rank, store
from ..presentation.renderers.superpower import SuperpowerPicker
try:
    from ..presentation.web.admin_api import WebAdminAPI
except ModuleNotFoundError as exc:
    if exc.name != "astrbot.api.web":
        raise
    WebAdminAPI = None
from ..infrastructure.persistence.plugin_data import PersistenceMixin
from ..infrastructure.fonts import FontPackService
from ..infrastructure.clients.steam import SteamClientMixin, initialize_steam_store_client, close_steam_store_client
from ..application.services.qq_menu_management import QQMenuManagementMixin
from ..shared.paths import ABILITIES_PATH
from .runtime_config import ConfigSaveError, apply_runtime_config, resume_groups


class SteamStatusMonitorV3(
    QQMenuManagementMixin,
    PollingTrackingMixin,
    StatusChangeTrackingMixin,
    SessionQuitMixin,
    NotificationTrackingMixin,
    AchievementTrackingMixin,
    StateBackedMonitorMixin,
    PersistenceMixin,
    SteamClientMixin,
    Star,
):

    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.monitor_state = MonitorStateStore()
        # 插件运行状态标志，重启后自动丢失
        if hasattr(self, '_ssm_running') and self._ssm_running:
            logger.error("当前插件已在运行中。请重启astrbot而非重载插件")
            return
        self._ssm_running = True
        self._poll_stopping = False
        self._plugin_version = "5.0.4"
        self.context = context
        # 分群管理：所有状态数据均以 group_id 为 key
        self.group_steam_ids = {}         # {group_id: [steamid, ...]}
        self.group_last_states = {}       # {group_id: {steamid: status}}
        self.group_last_quit_times = {}   # {group_id: {steamid: {gameid: quit_time}}}
        self.group_pending_logs = {}      # {group_id: {steamid: {gameid: log_dict}}}
        self.group_recent_games = {}      # {group_id: [gameid, ...]}
        self._session_meta = {}           # {(group_id, sid): {player_name, game_name, avatar_url}}
        self._game_name_cache = {}  # 修复: 游戏名缓存，防止 AttributeError
        from ..infrastructure.persistence.data_dir import ensure_plugin_data_dir
        from ..infrastructure.persistence.monitor_write import recover_monitor_files
        from .shell_import import prepare, import_rows
        self.data_dir = str(ensure_plugin_data_dir())
        # 旧版词条不随 v5.0.3 包分发（包内只有 assets/abilities_all_ages.txt 全年龄词条）；
        # 旧安装的 assets/abilities.txt 保留原处，由 apply_runtime_config 的过渡逻辑复制为本地 legacy。
        from ..infrastructure.clients.legacy_wordlist import legacy_wordlist_path
        self.superpower = SuperpowerPicker(ABILITIES_PATH, legacy_wordlist_path(self.data_dir))
        recover_monitor_files(self.data_dir)  # Before Shell preparation can read or merge existing files.
        self._shell_incomplete = True
        legacy = None
        try:
            legacy = prepare(config, self.data_dir, self)
        except (OSError, ValueError, TypeError, ConfigSaveError) as exc:
            logger.warning(f"[Shell] 导入未完成，请检查旧配置和数据文件后重载：{type(exc).__name__}")
        apply_runtime_config(self, config)
        self.price_candidates = PriceCandidateCache()
        self.next_poll_time = {}  # {group_id: {steamid: next_time}}
        # presence 运行时状态必须早于 _load_persistent_data 初始化：
        # 即使加载过程异常，轮询/结算路径也不会因属性缺失而崩溃。
        self._presence_online_since = {}
        self._presence_pending_offline = {}
        self._presence_known_online = {}  # Last valid Steam observations in this process.
        # PR74 的下线确认状态（结算后保留到下一个观测日），与 main 的进程内已知在线表并存。
        self._presence_settled_offline_at = {}
        self.font_pack = FontPackService(
            self.data_dir,
            proxy=self.proxy,
            enabled=bool(self.config.get("font_download_enabled", True)),
            pack_url=str(self.config.get("font_pack_url", "") or ""),
            timeout_sec=int(self.config.get("font_download_timeout_sec", 600) or 600),
        )
        self._font_pack_task = self.font_pack.ensure_ready()
        self._load_group_steam_ids()  # 新增：优先从 steam_groups.json 加载
        self._load_notify_session()
        self._load_push_groups()
        self.group_monitor_enabled = {}      # {group_id: bool} 监控开关
        self.group_achievement_enabled = {}  # {group_id: bool} 成就推送开关
        self._load_group_switches()
        self._load_notification_overrides()
        self._load_bind_data()
        self.monitor_admin = MonitorAdminService(self)
        try:
            if legacy is not None:
                import_rows(self, legacy, startup=True)
        except (OSError, ValueError, TypeError) as exc:
            logger.warning(f"[Shell] 映射未完全导入，请检查文件后重载：{type(exc).__name__}")
        largest = max(map(len, self.group_steam_ids.values()), default=0)
        if self.max_group_size < largest:
            self._invalid_runtime_settings.add("max_group_size")
            self.max_group_size = largest
            logger.warning("现有群人数超过配置容量，运行时按现有人数保护，请核对设置")
        self._load_persistent_data()
        if getattr(self, "_storage_errors", None):
            self._shell_incomplete |= bool(getattr(self, "_shell_pending", None) or getattr(self, "_shell_finish", False))
        else:
            from .shell_import import finish_startup
            try:
                finish_startup(self)
            except OSError:
                self._shell_incomplete = True
                logger.warning("[Shell] 进度保存失败，保留原始数据，检查权限后重载")
        # 成就监控
        self.achievement_monitor = AchievementMonitor(self.data_dir, steam_api_base=self.STEAM_API_BASE, proxy=self.proxy)
        self.achievement_monitor.key_owner = self
        # 首次启动：校验历史成就黑名单，自动移出被误拉黑（本身有成就）的游戏；仅执行一次
        if not self.achievement_monitor.is_blacklist_verified():
            self._achievement_blacklist_verify_task = asyncio.create_task(
                self.achievement_monitor.verify_blacklist_once()
            )
        self.achievement_poll_tasks = {}  # {(group_id, sid, gameid): asyncio.Task}
        self.achievement_snapshots = {}   # {(group_id, sid, gameid): [成就列表]}
        self.achievement_fail_count = {}    # 新增：成就查询失败计数
        # --- 新增：重启后自动推送 ---
        self.running_groups = set()  # 正在运行的群号集合
        self._qq_menu_lock = asyncio.Lock()
        self._platform_id = None  # 记录消息平台ID，用于WebUI自动补全通知目标
        # --- WebUI 群自动补全 notify_sessions ---
        # PR74 的统一恢复入口：先自动补全通知目标，再按 MonitorAdminService 的
        # 可轮询群规则恢复 running_groups（main 的手写循环由它取代）。
        resume_groups(self)
        if self.running_groups:
            logger.info(f"[SteamStatusMonitor] 自动恢复 {len(self.running_groups)} 个主监控群的轮询")
        # --- 新增：全局日志收集与统一输出 ---
        self._last_round_logs = []  # [(group_id, logstr)]
        # --- 新增：持久化数据脏标志 + 节流保存，避免高频写盘拖慢主循环 ---
        self._data_dirty = False          # 有变更待保存
        self._last_save_time = time.time() # 上次保存时间戳
        self._save_interval = 300          # 节流间隔（秒），300秒=5分钟
        # --- 插件启动时间戳 + 启动初始化期间的"陈旧群"标记（init 完成后清空） ---
        self._startup_time = time.time()  # Used by the group-state freshness helper.
        self._startup_stale_groups = {}
        # 主循环等待初始化任务完成，避免整分轮询抢在启动基线之前播报。
        # 两个任务仍独立保留引用，由 terminate 统一取消。
        self._poll_loop_task = asyncio.create_task(self.global_poll_and_log_loop())
        self._init_poll_task = asyncio.create_task(self.init_poll_time_once())
        # --- 排行榜功能：游玩时长记录 + 去重缓存 + 每日推送开关 ---
        self.play_records = {}              # {date_str: {steamid: {gameid: {name, minutes}}}}
        self.session_records = {}           # {steamid: [session_dict]} 甘特图/热力图数据
        self._session_dirty = False         # session 数据脏标志
        self._recorded_quit_cache = {}      # {(steamid, gameid): timestamp} 去重用
        self.ranking_service = RankingService(self)
        self.price_query = PriceQueryService(
            self,
            translator=lambda query: store.translate_game_query(self, query),
        )
        self._itad_http_client_task = asyncio.create_task(self.ITAD_CLIENT.initialize_http_client())
        self._steam_store_http_client_task = asyncio.create_task(
            initialize_steam_store_client(self)
        )
        self.monitor_control = MonitorControlService(self)
        self.player_status_view = PlayerStatusViewService(self)
        self.rank_view = RankViewService(self)
        self.rank_push_groups = []          # 开启了每日排行榜推送的群列表
        self.rank_push_all = False           # True=全群统一推送全局排行（只渲染一次）
        self._last_rank_push_date = None    # 记录上次推送日期，防止同一天重复推送
        self._load_play_records()
        self._load_session_records()
        self._load_rank_push_groups()
        self._rank_loop_task = asyncio.create_task(self.daily_rank_loop())
        # --- 通知合并缓冲区：SessionService 将开始/结束通知写入此队列，由主轮询统一 flush ---
        self._pending_end_notifications = {}  # {group_id: [notification_dict, ...]}
        # --- 游戏库新入库播报：独立服务 + 独立后台 task（默认 30 分钟一轮，不阻塞主轮询） ---
        self.owned_games = OwnedGamesService(self)
        self._owned_games_task = asyncio.create_task(self.owned_games.run_loop())
        # --- AstrBot Plugin Pages 管理后台 ---
        self.web_api = None
        if WebAdminAPI is not None and callable(getattr(context, "register_web_api", None)):
            self.web_api = WebAdminAPI(self)
            self.web_api.register_routes(context)
            logger.info("[WebAdmin] 管理页面已注册到 AstrBot 内置 WebUI")
        else:
            logger.warning("[WebAdmin] 宿主缺少 Plugin Pages 接口，仅启用指令和监控。请升级 AstrBot 后使用管理页面。")

    async def terminate(self):
        '''插件被卸载/停用时取消所有后台任务并保存持久化数据'''
        self._poll_stopping = True
        # 取消主轮询循环和初始化任务，防止重载/禁用后残留多实例并发
        pending = []
        for t in (
            getattr(self, '_poll_loop_task', None),
            getattr(self, '_rank_loop_task', None),
            getattr(self, '_rank_delivery_task', None),
            getattr(self, '_init_poll_task', None),
            getattr(self, '_manual_poll_task', None),
            getattr(self, '_font_pack_task', None),
            getattr(self, '_achievement_blacklist_verify_task', None),
            getattr(self, '_itad_http_client_task', None),
            getattr(self, '_steam_store_http_client_task', None),
            getattr(self, '_owned_games_task', None),
        ):
            if t and not t.done():
                t.cancel()
                pending.append(t)
        font_pack = getattr(self, 'font_pack', None)
        if font_pack:
            await font_pack.aclose()
        itad_client = getattr(self, 'ITAD_CLIENT', None)
        if itad_client is not None:
            await itad_client.close_http_client()
        if getattr(self, "price_query", None) is not None:
            await self.price_query.close()
        candidates = getattr(self, "price_candidates", None)
        if candidates is not None:
            candidates.clear()
        await close_steam_store_client(self)
        if hasattr(self, 'achievement_poll_tasks'):
            for task in self.achievement_poll_tasks.values():
                if task and not task.done():
                    task.cancel()
                    pending.append(task)
            self.achievement_poll_tasks.clear()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self.achievement_snapshots.clear()
        # 保存持久化数据（强制落盘，不节流）
        self._save_persistent_data(force=True)
        # 重置运行标志，允许下次重载正常初始化
        self._ssm_running = False

    @property
    def achievement_blacklist(self):
        """只读别名：与 AchievementMonitor 的持久化名单同源，消除双集合不同步。"""
        monitor = getattr(self, "achievement_monitor", None)
        return monitor.achievement_blacklist if monitor is not None else set()

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam on")
    async def steam_on(self, event: AstrMessageEvent):
        '''手动启动Steam状态监控轮询（分群）'''
        async for result in monitor.on(self, event):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam addid")
    async def steam_addid(self, event: AstrMessageEvent, steamid: str, at_user: str = "", nickname: str = ""):
        '''添加SteamID到本群监控列表（分群），支持逗号分隔多个ID，支持SteamID/个人资料链接/自定义ID/好友码
        末尾可加 @用户 [备注名] 绑定 QQ / 官方机器人用户 OpenID 与 SteamID'''
        async for result in monitor.addid(self, event, steamid, at_user, nickname):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam delid")
    async def steam_delid(self, event: AstrMessageEvent, steamid: str, group_id_param: str = ""):
        '''从监控组删除SteamID；支持好友码/链接；可选传群号跨群删除：/steam delid [SteamID/好友码/链接] [群号]'''
        async for result in monitor.delid(self, event, steamid, group_id_param):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam BL", alias={"steam bl"})
    async def steam_blacklist(self, event: AstrMessageEvent, action: str = "", value: str = ""):
        '''强制黑名单：/steam BL [AppID...] 加入并切黑名单；list 查看；del [AppID...] 删除'''
        async for result in ops.blacklist(self, event, action, value):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command(
        "steam achievement_blacklist",
        alias={
            "steam achievement_bl",
            "steam achbl",
            "steam ABL",
            "steam abl",
        },
    )
    async def steam_achievement_blacklist(self, event: AstrMessageEvent, action: str = "", value: str = ""):
        '''查看/管理成就查询黑名单（AppID/游戏名/时间/原因）；别名 achievement_bl / achbl / ABL / abl'''
        async for result in achievement_admin.achievement_blacklist(self, event, action, value):
            yield result

    @filter.permission_type(filter.PermissionType.MEMBER)
    @filter.command("steam game")
    async def steam_game(self, event: AstrMessageEvent, appid: str):
        """查询 Steam 游戏详情并生成详情卡片。"""
        async for result in store.game(self, event, appid):
            yield result

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def steam_price_selection(self, event: AstrMessageEvent):
        """接收群聊或私聊中的候选游戏序号。"""
        async for result in store.handle_selection(self, event):
            yield result

    @filter.permission_type(filter.PermissionType.MEMBER)
    @filter.command("steam price")
    async def steam_price(self, event: AstrMessageEvent, query: str):
        """价格查询（多个匹配时列出候选并等待回复序号）。"""
        async for result in store.price(self, event, False, "price"):
            yield result

    @filter.permission_type(filter.PermissionType.MEMBER)
    @filter.command("steam px")
    async def steam_px(self, event: AstrMessageEvent, query: str):
        """价格查询快捷版（price 缩写）：无需回复序号，直接返回第一条匹配游戏的价格。"""
        async for result in store.price(self, event, True, "px"):
            yield result

    @filter.permission_type(filter.PermissionType.MEMBER)
    @filter.command("steam list")
    async def steam_list(self, event: AstrMessageEvent):
        '''列出本群所有玩家当前状态（分群）'''
        async for result in monitor.list_status(self, event):
            yield result

    @filter.permission_type(filter.PermissionType.MEMBER)
    @filter.command("steam config")
    async def steam_config(self, event: AstrMessageEvent):
        '''显示当前插件配置（敏感信息已隐藏）'''
        async for result in ops.config(self, event):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam set")
    async def steam_set(self, event: AstrMessageEvent, key: str, value: str):
        '''设置配置参数，立即生效（如 steam set fixed_poll_interval 600）'''
        async for result in ops.set_config(self, event, key, value):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam style")
    async def steam_style(self, event: AstrMessageEvent, target_style: str = ""):
        '''查看或一键切换全局图片渲染主题（glass=毛玻璃 / classic=经典）'''
        async for result in ops.style(self, event, target_style):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam rs")
    async def steam_rs(self, event: AstrMessageEvent):
        '''清除所有状态并初始化（重启插件用）'''
        async for result in ops.rs(self, event):
            yield result

    @filter.permission_type(filter.PermissionType.MEMBER)
    @filter.command("steam rank")
    async def steam_rank(self, event: AstrMessageEvent, period: str = ""):
        '''查看本群玩家游戏时长排行榜（默认今日，可选 week/month）'''
        async for result in rank.rank(self, event, period):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam allrank")
    async def steam_allrank(self, event: AstrMessageEvent, period: str = ""):
        '''查看所有群玩家游戏时长排行榜（默认今日，可选 week/month）'''
        async for result in rank.allrank(self, event, period):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam rank_on")
    async def steam_rank_on(self, event: AstrMessageEvent, param: str = ""):
        '''每日排行榜推送管理；参数: all=全局排行, list=查看状态, test=即刻推送, del [群号]=删除推送'''
        async for result in rank.rank_on(self, event, param):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam qq菜单同步")
    async def steam_qq_menu_sync(self, event: AstrMessageEvent):
        """创建或更新 QQ 官方机器人指令面板。"""
        async for result in ops.qq_menu_sync(self, event):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam qq菜单状态")
    async def steam_qq_menu_status(self, event: AstrMessageEvent):
        """查询 QQ 官方机器人指令面板状态。"""
        async for result in ops.qq_menu_status(self, event):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam qq菜单删除")
    async def steam_qq_menu_delete(self, event: AstrMessageEvent):
        """删除本插件记录的 QQ 官方机器人指令面板。"""
        async for result in ops.qq_menu_delete(self, event):
            yield result

    @filter.permission_type(filter.PermissionType.MEMBER)
    @filter.command("steam help")
    async def steam_help(self, event: AstrMessageEvent):
        '''显示所有指令帮助'''
        async for result in ops.help(self, event):
            yield result

    @filter.permission_type(filter.PermissionType.MEMBER)
    @filter.command("steam openbox")
    async def steam_openbox(self, event: AstrMessageEvent, steamid: str):
        '''查询指定SteamID的全部API返回信息'''
        async for result in store.openbox(self, event, steamid):
            yield result

    @filter.permission_type(filter.PermissionType.MEMBER)
    @filter.command("steamwho")
    async def steam_who(self, event: AstrMessageEvent, qq: str = ""):
        '''查询指定QQ绑定的Steam玩家状态（ /steamwho @用户 或 /在干嘛 @用户 ）'''
        async for result in monitor.who(self, event, qq):
            yield result

    @filter.permission_type(filter.PermissionType.MEMBER)
    @filter.command("在干嘛")
    async def steam_zai_gan_ma(self, event: AstrMessageEvent, qq: str = ""):
        '''/在干嘛 @用户 —— steamwho 的别名'''
        async for result in monitor.who(self, event, qq):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam off")
    async def steam_off(self, event: AstrMessageEvent):
        '''彻底停止本群Steam状态监控轮询，释放轮询资源'''
        async for result in monitor.off(self, event):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam achievement_on")
    async def steam_achievement_on(self, event: AstrMessageEvent):
        """开启本群Steam成就推送"""
        async for result in monitor.achievement_on(self, event):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam achievement_off")
    async def steam_achievement_off(self, event: AstrMessageEvent):
        """关闭本群Steam成就推送"""
        async for result in monitor.achievement_off(self, event):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam test_presence_render")
    async def steam_test_presence_render(self, event: AstrMessageEvent, steamid: str, kind: str = "online", duration_min: float = 120):
        '''测试用户上线/下线图片渲染（steam test_presence_render [steamid] [online|offline] [时长分钟可选]）'''
        async for result in ops.test_presence_render(self, event, steamid, kind, duration_min):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam test_achievement_render")
    async def steam_test_achievement_render(self, event: AstrMessageEvent, steamid: str, gameid: int, count: int = 3, style: str = ""):
        '''测试成就消息渲染效果（steam test_achievement_render [steamid] [gameid] [数量] [glass|classic可选]）'''
        async for result in ops.test_achievement_render(self, event, steamid, gameid, count, style):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam test_game_start_render")
    async def test_game_start_render(self, event: AstrMessageEvent, steamid: str, gameid: int, style: str = ""):
        '''测试开始游戏图片渲染效果（steam test_game_start_render [steamid] [gameid] [glass|classic可选]）'''
        async for result in ops.test_game_start_render(self, event, steamid, gameid, style):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam test_game_end_render")
    async def steam_test_game_end_render(self, event: AstrMessageEvent, steamid: str, gameid: int, duration_min: float = 120, end_time: str = None, tip_text: str = None, style: str = ""):
        '''测试游戏结束图片渲染（steam test_game_end_render [steamid] [gameid] [时长分钟] [结束时间 可选] [提示 可选] [glass|classic可选]）'''
        async for result in ops.test_game_end_render(self, event, steamid, gameid, duration_min, end_time, tip_text, style):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam test_owned_render")
    async def steam_test_owned_render(self, event: AstrMessageEvent, steamid: str, appid: int, mode: str = "", style: str = ""):
        '''测试新入库播报富卡渲染（steam test_owned_render [steamid] [appid] [plain|glass|classic]）'''
        async for result in ops.test_owned_render(self, event, steamid, appid, mode, style):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam fonts")
    async def steam_fonts(self, event: AstrMessageEvent, param: str = ""):
        '''字体包管理；参数: download=立即下载, clean=清理缓存'''
        async for result in ops.fonts(self, event, param):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam清除缓存")
    async def steam_clear_cache(self, event: AstrMessageEvent):
        '''清除所有头像、封面图等图片缓存（慎用）'''
        async for result in ops.clear_cache(self, event):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam clear_allids")
    async def steam_clear_allids(self, event: AstrMessageEvent):
        '''删除所有群聊的所有已监控SteamID，并清空相关状态数据'''
        async for result in monitor.clear_allids(self, event):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam clear_groupids")
    async def steam_clear_groupids(self, event: AstrMessageEvent, group_id: str):
        '''删除指定群聊的所有已监控SteamID，并清空相关状态数据'''
        async for result in monitor.clear_groupids(self, event, group_id):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam alllist")
    async def steam_alllist(self, event: AstrMessageEvent, mode: str = "img"):
        '''所有群聊玩家状态（默认图片，steam alllist text 输出文本）'''
        async for result in monitor.alllist(self, event, mode):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam push_group")
    async def steam_push_group(self, event: AstrMessageEvent, steamid: str):
        '''将本群加入指定SteamID的联动推送组（不重复轮询，仅同步推送）'''
        async for result in monitor.push_group(self, event, steamid):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam delpush_group")
    async def steam_delpush_group(self, event: AstrMessageEvent, steamid: str, target_group: str = ''):
        '''将当前群/指定群从SteamID的联动推送组移除；可传 target_group 指定群号'''
        async for result in monitor.delpush_group(self, event, steamid, target_group):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("steam syncgames")
    async def steam_syncgames(self, event: AstrMessageEvent, param: str = ""):
        '''手动同步本群玩家游戏库（默认仅更新基线；syncgames now 立即播报新增）'''
        async for result in ops.syncgames(self, event, param):
            yield result

    @filter.permission_type(filter.PermissionType.MEMBER)
    @filter.command("steam mygames")
    async def steam_mygames(self, event: AstrMessageEvent, query: str = ""):
        '''查询本人绑定的 Steam 游戏库（数量 / 最近入库 / 关键词检索）'''
        async for result in ops.mygames(self, event, query):
            yield result

    # LLM 工具注册桩在入口 main.py 的 Main 上：AstrBot 按入口模块路径绑定插件
    # 实例，注册在 src/ 子模块里不会绑定，调用时会把 event 当成 self。
    # 这里保留纯实现便于单测；**_ignored 吞掉官方链路额外传入的 event 关键字参数。
    async def steam_owned_games(
        self,
        event: AstrMessageEvent,
        /,
        query: str = "",
        offset: int = 0,
        limit: int = 20,
        **_ignored,
    ) -> str:
        '''查询当前消息发送者本人绑定的 Steam 游戏库（游戏总数 / 关键词检索 / 最近入库记录）。
        只能查询发送者自己的绑定，不能查询其他用户，也不接受指定其他 QQ 或 SteamID。

        Args:
            query(string): 游戏名关键词；留空时返回游戏库总数与最近入库记录
            offset(number): 分页起始位置，默认 0
            limit(number): 每页返回数量（1-50），默认 20
        '''
        result = await self.owned_games.list_for_sender(
            event.get_sender_id(), query=query, offset=offset, limit=limit,
        )
        return json.dumps(result, ensure_ascii=False)
