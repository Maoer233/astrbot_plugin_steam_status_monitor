# Steam 状态监控插件V3 ![MIT](https://img.shields.io/badge/LICENSE-MIT-blue?style=flat-square) ![Python](https://img.shields.io/badge/Python-3.12-blue?style=flat-square) ![AstrBot](https://img.shields.io/badge/AstrBot-%3E%3D4.24.2-purple?style=flat-square) [![Stars](https://img.shields.io/github/stars/Maoer233/astrbot_plugin_steam_status_monitor?style=flat-square)](https://github.com/Maoer233/astrbot_plugin_steam_status_monitor) [![Last Commit](https://img.shields.io/github/last-commit/Maoer233/astrbot_plugin_steam_status_monitor?style=flat-square)](https://github.com/Maoer233/astrbot_plugin_steam_status_monitor) [![PRs Welcome](https://img.shields.io/badge/PRs-welcome-brightgreen?style=flat-square)](https://github.com/Maoer233/astrbot_plugin_steam_status_monitor/pulls)

> 💬 **交流群：881855879**  
> 反馈功能建议、报告问题、闲聊都欢迎喵~

## 访问统计
![访问统计](https://count.getloli.com/get/@astrbot_ssm?theme=rule34)

本插件是专为AstrBot设计的插件，用于定时轮询 Steam Web API，监控指定玩家的在线/离线/游戏状态变更，并在状态变化时推送通知。支持多 SteamID 监控，自动记录游玩日志，支持群聊分组，数据持久化，支持丰富指令。

## 快速开始

1. 在 **插件设置** 填写 Steam Web API Key。多个 Key 用逗号分隔，留空保留已有值。没有 Plugin Pages 的旧版 AstrBot 可在宿主插件配置中设置，并通过群聊指令使用监控。
2. 在 **群聊管理 → 添加监控** 选群，粘贴 SteamID64 或个人资料链接，点「暂存添加」，核对玩家和目标群后提交。同一玩家只轮询一次，其他群接收分发。
3. 只想统计时长时，在 **群聊管理 → 通知偏好** 关闭相应播报，不要暂停主群监控。未收到预期通知时，先查「运行诊断」和「监控健康检查」。

**升级前请备份配置和插件数据目录。** 从 [Shell 版](https://github.com/1592363624/astrbot_plugin_steam_status_monitor_shell) 迁移时，先停用旧插件并保留其配置与数据，勿同时运行两个版本。关系快照不含完整历史，不能替代原目录备份。

[迁移、批量编辑、备份恢复与投递排查指南](docs/monitor-management.md) · [开发与验证文档](docs/README.md)

## 功能特性
- 支持定时轮询多个 SteamID 的状态，分群管理，每个群聊可独立配置监控玩家
- 检测玩家上线、下线、开始/切换/退出游戏等状态变更，自动推送游戏启动/关闭提醒
- **游玩会话状态机**：一局游戏只有一个所有者；切到另一款游戏立即结算上一局；同一游戏 180 秒内假退出不重复推结束卡
- **监控开关持久化**：`/steam on` / `/steam off` 写入 `group_switches.json`，重启后仍记住本群开关
- 成就变动自动推送提醒
- **头像框渲染**：开始游戏/结束游戏/list/rank 均支持 Steam 头像框，本地优先缓存 7 天
- **游戏时长排行榜**：支持  / ，按数字天数查询，凌晨 4:00 天分界
- 游戏时长排行榜：支持  本群排行和  所有群排行，可按数字天数查询
- 智能轮询 + 固定轮询双模式可切换，默认为1-30分钟查询一次状态，取决于steam的上次在线时间
- 持久化记录玩家游玩日志，重启bot后状态不会丢失
- **批量查询优化**：每批最多查询 100 个 SteamID，主群与分发群共享状态轮询，减少重复请求；仍受 Steam 限流约束。
- **多种 ID 输入格式**：`addid` 现支持 SteamID64、个人资料链接、自定义 vanity URL、`s.team` 短链、8 位好友码等多种格式
- **通知开关精细化**：可独立控制游戏结束通知、成就推送、以及图片/文本推送方式
- **通知偏好**：按接收群和玩家设置播报类型及静默时段，图文发送方式仍由全局配置控制。
- **全局图片主题**：默认 `classic`（经典原版），可切换到 `glass`（毛玻璃极光）。上下线图只在 `glass` 下可用。
- **结束卡长名**：长游戏名按开始卡同一套策略拉长画布并换行，不再截断
- **无效会话过滤**：跳过空群号 / `GroupMessage:0_` 等无法投递的 QQ 会话；QQ 官方机器人群 OpenID 可作为监控键和推送目标
- **超时不堵结束卡**：Steam 查询超时期间仍结算到期会话并立刻推送结束通知，不会攒到下次开局
- **网络代理支持**：可配置 http / https / socks5 代理，改善网络环境下的数据获取稳定性
- **字体运行时下载**：商店包不含约 39MB CJK 字体；启动后后台从 [fonts-bundle](https://github.com/Maoer233/astrbot_plugin_steam_status_monitor/releases/tag/fonts-bundle) 下载并校验，可用 `/steam fonts` 查看进度。下载完成前卡片可能暂时缺字
- **性能优化**：节流写盘、单点异常隔离、批量预拉取，避免拖慢 AstrBot 主进程与 WebUI
- **原生逐指令权限**：每条指令使用 AstrBot 框架的 `admin/member` 权限，不再维护插件内部权限等级
- **AstrBot 内置管理页**：仪表盘、群聊、绑定、每日推送和权限管理直接集成在 AstrBot WebUI，无需额外端口
- **权限配置同步**：内置管理页的“指令权限”直接读写 AstrBot 框架配置，并同步当前运行时权限
- **命令层分层**：`/steam` 指令仍由 AstrBot 注册；名单、启停、价格、排行规则在应用服务，命令文件只做解析和回文。对外指令名、权限和数据目录不变
- **游戏库新入库播报**（默认关闭）：独立后台任务默认每 30 分钟检测被监控玩家 Steam 库新增游戏，播报「新入库」卡片（含玩家头像、头像框、名称、游戏库总数、商店描述与评价）；首轮只建基线不播报，支持抖动抑制、失败补发与每日 API 预算保护
- **游戏库查询**：`/steam syncgames [now]` 手动同步本群游戏库；`/steam mygames [关键词]` 与群内 AI 助手（`steam_owned_games` 工具）查询本人绑定游戏库（仅限本人）

## 默认轮询间隔说明（智能轮询模式）
| 玩家最近在线时间      | 轮询间隔 |
|----------------------|---------|
| 游戏中               | 1分钟   |
| 12分钟内             | 3分钟   |
| 12分钟~3小时         | 5分钟   |
| 3小时~24小时         | 10分钟  |
| 24~48小时            | 20分钟  |
| 超过48小时           | 30分钟  |

## 快速上手
1. 在AstrBot网页后台的配置中配置 Steam_Web_API_Key：[点击获取](https://steamcommunity.com/dev/apikey)
2. 在AstrBot网页后台的配置中配置 SGDB_API_KEY（用于获取封面图，可选）：[点击获取](https://www.steamgriddb.com/profile/preferences/api)
3. 在需要进行提醒的群聊输入指令添加要监控的玩家（以下格式均支持）：
   - `/steam addid 7656119xxxxxxxxx`（SteamID64）
   - `/steam addid https://steamcommunity.com/profiles/7656119xxxxxxxxx`（个人资料链接）
   - `/steam addid https://steamcommunity.com/id/customname`（自定义 vanity URL）
   - `/steam addid https://s.team/p/7656119xxxxxxxxx`（s.team 短链）
   - `/steam addid 123456789`（8 位好友码）
4. 启动轮询：
   `/steam on`  启动本群 Steam 状态监控，后续状态变更会自动推送。
5. 如需使用管理页面，在 AstrBot WebUI 的插件详情中打开“Steam 状态监控”页面。想使用毛玻璃主题时，可保存 `glass`，或由管理员执行 `/steam style glass`；`/steam style classic` 切回经典主题，无需重启。

## 配置项说明

AstrBot 原生插件配置和 WebUI 使用同一份配置。原生端保存并完成重载后，WebUI 可见页面每 4 秒检查一次变化，切回窗口也会检查。有未保存修改时保留输入并提示冲突；请先复制草稿，重新读取后再修改。WebUI 保存后，**重新打开**原生配置弹窗查看新值，避免用此前打开的旧表单覆盖新配置。两边都以保存为准，不同步未提交的输入。

在 **插件设置 → 每日排行榜** 选择自动推送开关和时间。也可到 **每日排行榜** 页面一起管理接收群和统计范围。默认按服务器时间每天 08:30 推送，未订阅群不会收到。监控映射与 QQ 官方机器人设置可从插件设置跳转；面板 ID 自动维护，密钥和私聊提醒目标不回显。

| 配置项 | 说明 | 默认值 |
|-------|------|-------|
| `steam_api_key` | Steam Web API Key，多个用逗号分隔 | — |
| `steam_group_mapping` | 群聊管理 → 高级导入，每行 SteamID64 加竖线和目标群或会话；移出清单不会停止监控 | [] |
| `rank_push_enabled` | 每日排行榜自动推送；暂停后保留时间、订阅和统计范围，仍可手动测试 | true |
| `rank_push_hour` | 每日排行榜推送小时，整数 0–23，保存后立即生效 | 8 |
| `rank_push_minute` | 每日排行榜推送分钟，整数 0–59，保存后立即生效 | 30 |
| `enable_failure_blacklist` | 成就当天累计失败十次后自动拉黑，不影响明确无统计的游戏及手动操作 | true（迁移时沿用 Shell 设置） |
| `sgdb_api_key` | SteamGridDB API Key（用于封面图） | — |
| `poll_alert_session` | 连续轮询失败提醒，在原生配置或 WebUI 插件设置 → 监控与轮询中填写 `平台实例ID:FriendMessage:管理员ID` | 空（仅日志） |
| `fixed_poll_interval` | 固定轮询间隔（秒），为 0 时使用智能轮询 | 0 |
| `smart_poll_intervals` | 智能轮询各状态间隔（分钟，逗号分隔） | `1,3,5,10,20,30` |
| `retry_times` | 状态查询每批默认尝试次数上限，包含首次请求；轮换 Key 不增加上限 | 3 |
| `max_group_size` | 单群最大监控人数 | 20 |
| `game_filter_mode` | 游戏过滤模式（全部游戏/白名单/黑名单，修改后立即生效） | 全部游戏 |
| `game_filter_ids` | 过滤 AppID 列表（逗号分隔，修改后立即生效） | 空 |
| `detailed_poll_log` | 详细轮询日志开关 | true |
| `enable_achievement_poll` | 成就轮询推送开关 | true |
| `image_render_style` | 全局图片主题：`classic`（经典原版）或 `glass`（毛玻璃极光）；旧配置缺键时也使用 `classic` | `classic` |
| `enable_steam_style` | 仅 `classic` 列表生效：`true` 使用 Steam 好友列表，`false` 使用原 V3 卡片；`glass` 列表不受此项影响 | false |
| `enable_game_end_notify` | 游戏结束通知开关 | true |
| `enable_game_start_notify` | 游戏开始通知的全局默认开关，不影响时长记录 | true |
| `superpower_wordlist` | 游戏开始卡片「今天的超能力」词条来源：`all_ages`（全年龄词条，默认）、`legacy`（旧版词条；不随包分发，需在设置页点击「下载旧版词条」，或旧版安装升级时自动沿用）、`custom`（自定义）；缺键/空值回退 `all_ages` | `all_ages` |
| `superpower_custom_words` | 自定义超能力词条，每行一条（也支持逗号/顿号分隔），最多 200 条、每条 30 字；仅在 `superpower_wordlist=custom` 时生效，留空回退全年龄词条 | 空 |
| `enable_network_fluctuation_notify` | 网络波动通知开关（纯文本） | true |
| `enable_user_online_notify` | 用户上线通知方向开关，受轮询间隔影响 | false |
| `enable_user_offline_notify` | 用户下线通知方向开关，附本次在线时长（已知时）；至少 180 秒防抖 | false |
| `enable_presence_image` | 上下线图片偏好：仅 `glass` 且全局允许发图时生效；切到 `classic` 不清空偏好 | false |
| `notify_send_image` | 通知发送图片开关 | true |
| `notify_send_text` | 通知发送文本开关 | true |
| `notify_quiet_hours` | 静默时段（免打扰），格式 `起始小时,结束小时`（整点 0–23）；`0,8` = 00:00–07:59，`23,8` = 23:00–次日 07:59，`0,0` 或两值相同 = 关闭；非法值按关闭处理。仅跳过播报，轮询与数据记录照常，命中即丢弃不补发 | `0,0` |
| `enable_proxy` | 启用网络代理 | false |
| `proxy_url` | 代理链接（如 `http://127.0.0.1:7890`） | 空 |
| `font_download_enabled` | 启动后自动下载 CJK 字体包 | true |
| `font_pack_url` | 自定义字体包 URL（须 https，仍按清单校验） | 空 |
| `font_download_timeout_sec` | 字体包下载超时（秒） | 600 |
| `enable_owned_games_notify` | 游戏库新入库播报的全局默认开关（首次同步只建基线不播报） | false |
| `owned_games_poll_interval` | 游戏库轮询间隔（秒，最小 600） | 1800 |
| `owned_games_include_free` | 游戏库是否包含玩过的免费游戏 | true |
| `owned_games_max_per_notify` | 单轮最多渲染卡片数（1-20，超出仅文本列出，仅详细模式生效） | 5 |
| `owned_games_notify_style` | 新入库播报样式：`auto` 按数量自动选 / `detailed` 逐款富卡 / `compact` 合并清单图 | auto |
| `owned_games_auto_compact_threshold` | auto 模式下改用合并图的款数阈值（1-20） | 3 |
| `owned_games_compact_page_size` | 简洁模式每页游戏数（1-20，超出自动分页） | 8 |
| `owned_games_compact_max_pages` | 简洁模式单轮最多页数（1-10，超出本轮不播报但记入最近入库） | 3 |
| `owned_games_compact_cover_concurrency` | 简洁模式封面下载并发（1-8） | 4 |
| `owned_games_daily_budget` | 游戏库每日 API 预算（按凌晨 4 点分界） | 3000 |
| `owned_games_ignore_appids` | 忽略的 AppID（逗号分隔，入库不播报） | 空 |
| `owned_games_grace_days` | 抖动抑制窗口（天，免费周末等临时入库） | 7 |

> 上线和下线推送默认各自关闭。启用对应方向后，`glass` 根据图片偏好和全局图文开关发送图文、仅图、仅文或不发送；`classic` 不发上下线图，仅在全局允许发文字时推送。静默时段仍不推送。
>
> 离线确认窗至少 180 秒，窗内重新上线不发离线通知；还需等到窗口到期后的有效离线观测，不保证在第 180 秒准时推送。同一玩家按 SteamID 共享离线确认窗口，是否播报由各接收群分别判断；上线检测受轮询间隔影响，通常有 3–30 分钟延迟。
>
> 带「修改后重启AstrBot生效」标注的配置项需重启后生效。

## 注意事项
- 获取速度与是否成功获取 Steam 数据取决于网络环境。建议通过加速或代理（现已内置代理配置项）来保证稳定的查询状态。
- 只清理一个群请用“删除群”或 `/steam clear_groupids [群号]`。**`/steam clear_allids` 会清除所有群的监控关系**，请先备份。
- 修改插件参数后如出现重复通知，重载插件即可停掉旧轮询；仍异常时再重启 AstrBot。
- 如果出现未知的无法提醒，但轮询显示正常的情况，请使用 `/steam on/off` 进行修复。`/steam off` 会持久保存，重启后本群仍保持关闭。
- `/steam addid`、`/steam on`、`/steam push_group`、排行榜推送只能在群聊使用。NapCat / go-cqhttp 用数字群号；QQ 官方机器人用群 OpenID（不要填普通 QQ 群号）。联动群也要在目标群里执行一次命令，才能记下该群的投递会话。
- `/steam addid ... @用户`、`/steamwho`、`/在干嘛` 在官方机器人下绑定的是用户 OpenID，不是普通 QQ 号。`/steam rank_on del` 删除推送时不要改 OpenID 大小写。
- Steam 查询出现 `ConnectTimeout` / `ReadTimeout` 时，结束卡仍会按时发出，不会等到下次开局才补发。网络不稳定时建议开启代理。
- 监控人数较多时，建议适当调高 `max_group_size` 并保持智能轮询，以兼顾时效与 Steam 限流。
- Steam 摘要同一时刻只有一个 `gameid`，插件不能识别「同时玩多款游戏」，A→B 会视为切换并立即结算 A。
- `5.0.1` 版本不包含字体二进制：HarmonyOS Sans SC 文件对应版本的再分发授权未核验。运行时沿用 `assets/fonts/manifest.json` 的下载和校验机制；也可使用有权在本地使用的已安装字体。字体尚未就绪时，图片可能缺字。可用 `/steam fonts` 查看状态，`/steam fonts download` 下载，`/steam fonts clean` 仅清理插件数据目录中受管的字体，不删除程序素材或系统字体。

## 演示截图
![开始游戏示例](https://raw.githubusercontent.com/Maoer233/astrbot_plugin_steam_status_monitor/main/assets/images/str.png)
![结束游戏示例](https://raw.githubusercontent.com/Maoer233/astrbot_plugin_steam_status_monitor/main/assets/images/stop.png)
![成就推送示例](https://raw.githubusercontent.com/Maoer233/astrbot_plugin_steam_status_monitor/main/assets/images/achievement.png)
![WebUI 管理后台](https://raw.githubusercontent.com/Maoer233/astrbot_plugin_steam_status_monitor/main/assets/images/webui.png)
![List 玩家列表](https://raw.githubusercontent.com/Maoer233/astrbot_plugin_steam_status_monitor/main/assets/images/list.png)
![价格查询示例](https://raw.githubusercontent.com/Maoer233/astrbot_plugin_steam_status_monitor/main/assets/images/price.png)
![游戏库新入库播报](https://raw.githubusercontent.com/Maoer233/astrbot_plugin_steam_status_monitor/main/assets/images/owned_games.png)


## QQ 官方机器人后台配置面板

### 功能用途

插件 WebUI 左侧的 **QQ 官方机器人** 页面用于集中维护 QQ 开放平台接入参数和 QQ 指令面板参数，支持读取、修改、保存及恢复默认配置。后端会再次校验所有输入，机器人密钥在页面读取时自动脱敏，不会以明文回显。

> 该页面保存的是本插件使用的 QQ 官方机器人参数，不会自动修改 AstrBot“机器人”页面中的适配器配置。开启“后台 QQ 官方机器人配置”后，插件同步 QQ 指令面板时优先使用这里保存的 AppID 和密钥；关闭后继续使用当前 QQ 官方适配器的凭据。

### 配置项说明

| 配置项 | 说明 | 格式要求 |
| --- | --- | --- |
| 启用状态 | 是否让插件使用本面板中的 QQ 官方机器人凭据 | 开启时 AppID、密钥必填 |
| 机器人 AppID | QQ 开放平台分配的机器人 AppID | 5～20 位数字 |
| 机器人密钥 | QQ 开放平台分配的机器人 Secret | 8～256 个不含空白的字符；读取时脱敏 |
| 回调地址 | Webhook 接入使用的公网回调 URL | 完整的 `http://` 或 `https://` URL，不得包含用户名或密码 |
| 消息格式 | QQ 消息的目标格式 | `plain`（纯文本）或 `markdown` |
| 启用 QQ 指令面板 | 是否允许执行 `/steam qq菜单同步` | 布尔开关 |
| 使用场景 | 指令面板生效的会话类型 | `group`（群聊）或 `c2c`（单聊） |
| 目标群 OpenID | 指令面板关联的 QQ 官方群标识 | 每行一个或逗号分隔；不能填写普通 QQ 群号 |
| 群指令菜单项 | QQ 客户端菜单中显示的指令名称、说明和顺序 | 最多 20 项；指令必须以 `/` 开头且不能重复 |

### 自定义群指令菜单

后台的 **群指令菜单项** 模块用于决定 QQ 官方机器人菜单中展示哪些指令。每个菜单项由“指令”和“说明”组成，支持添加、删除以及通过上下按钮调整显示顺序；删除全部菜单项后，同步结果中不会展示指令。

该模块只维护 QQ 客户端中的菜单入口，不会自动注册或实现新的机器人指令。添加的指令必须已由本插件或 AstrBot 中的其他插件提供，否则用户点击后机器人无法处理。修改菜单后需要先保存配置，再执行 `/steam qq菜单同步` 将最新内容提交到 QQ 开放平台。

### 使用步骤

1. 打开插件 WebUI，进入左侧 **QQ 官方机器人**。
2. 填写 AppID、密钥；Webhook 模式再填写回调地址。
3. 选择消息格式、指令面板场景并按需填写目标群 OpenID。
4. 在 **群指令菜单项** 中添加、删除或排序需要展示的指令，并填写对应说明。
5. 开启相应状态后点击 **保存配置**。输入不合法时页面会显示具体错误且不会保存。
6. 重载插件，然后在目标 QQ 官方群中执行 `/steam qq菜单同步`；目标群 OpenID 留空时，插件会从当前官方群事件自动获取。
7. 需要清除本面板配置时点击 **恢复默认**；确认后会清空 AppID、密钥、回调地址、目标群及已保存的面板 ID，并恢复默认菜单项。

### 注意事项

- AppID 和密钥属于敏感凭据，请勿截图、提交到 Git 或发送给他人。
- 页面显示的 `******` 是固定掩码，不包含密钥尾缀。省略密钥字段或原样提交掩码会保留原密钥；显式清空需使用清空选项。
- 回调地址只负责配置记录与格式校验，实际 Webhook 可达性、签名验证和 QQ 开放平台登记仍需在对应适配器及开放平台完成。
- `markdown` 是否可发送取决于机器人账号当前拥有的 QQ 开放平台能力。
- 普通 QQ 群号不能转换为群 OpenID。若不确定，请留空并从目标 QQ 官方群执行同步命令。
- 修改 AppID、密钥或启用状态后建议重载插件；修改指令面板参数后重新执行同步命令。

## 模块结构（开发者）

根目录 `main.py` 仍是 AstrBot 加载入口。业务在 `src/`：

| 位置 | 职责 |
| --- | --- |
| `src/plugin/steam_status_monitor.py` | 组合根：构造服务、生命周期、`@filter` 注册桩 |
| `src/application/services/` | 名单、启停、价格编排、排行记账、读模型、会话 |
| `src/presentation/commands/` | `monitor` / `store` / `rank` / `ops`：解析事件、调服务、回文/出图 |
| `src/presentation/renderers/`、`src/presentation/web/` | 卡片渲染与 AstrBot 管理页 |
| `src/infrastructure/` | Steam / ITAD / 字体 / JSON 落盘 |
| `src/domain/` | 轮询间隔、会话状态机、监控状态 |

AstrBot 只扫描 `Star` 子类上的命令装饰器，注册桩必须留在插件主体，不能为了行数做动态注册。决策见 [`docs/adr/adr-command-layer-split.md`](docs/adr/adr-command-layer-split.md)，复盘见 [`REFACTORING.md`](REFACTORING.md) 第 10 节。

## 指令列表
- `/steam on` 启动本群Steam状态监控（开关会落盘，重启后仍开启）
- `/steam off` 停止本群Steam状态监控（开关会落盘，重启后仍关闭；本群不再接收开始/结束卡）
- `/steam price [游戏名或 Steam 链接]` 查询游戏价格、史低与地区对比
- `/steam px [游戏名]` 价格查询快捷版，无需回复序号，直接返回第一条匹配游戏的价格
- `/steam fonts` 查看字体包下载状态（检测 CJK 字体是否就绪，缺字时卡片可能暂缺文字）
- `/steam fonts download` 立即下载字体包并显示进度
- `/steam fonts clean` 清理已下载的字体缓存
- `/steam list` 列出本群所有玩家当前状态
- `/steam alllist [img|text]` 列出所有群聊玩家状态（默认图片，`text` 纯文本输出）
- `/steam config` 查看可公开的配置摘要，不返回密钥或会话路由
- `/steam style [glass|classic]` 查看当前主题，或即时切换全局图片主题（管理员）
- `/steam set [参数] [值]` 设置配置参数（如 `/steam set poll_interval_sec 30`）
- `/steam addid [SteamID/链接/好友码] [@用户] [备注名]` 添加玩家并可选 **@用户** 绑定（通过 @ 群成员完成QQ绑定，支持多种格式）
- `/steam delid [SteamID/好友码/链接]` 从本群监控列表删除SteamID
- `/steam clear_groupids [群号]` 清理指定群的监控与分发，保留其他群的订阅；仍有分发但无可用接替群时取消清理
- `/steam BL [AppID]` 强制加入游戏黑名单（逗号/全角逗号/空格分隔多个，自动切换为黑名单模式，立即生效）
- `/steam BL list` 查看当前过滤模式与黑名单
- `/steam BL del [AppID]` 从黑名单删除（支持多个 AppID）
- `/steam push_group [SteamID]` 添加id到联动推送的副群（轮询一次通知多个群聊）
- `/steam delpush_group [SteamID]` 删除id联动推送的副群
- `/steam openbox [SteamID/好友码/链接]` 查看指定SteamID的全部详细信息
- `/steam syncgames [now]` 手动同步本群玩家游戏库（默认仅更新基线不播报；`now` 立即播报本轮新增）
- `/steam mygames [关键词]` 查询本人绑定的游戏库（数量 / 最近入库 / 关键词检索，仅限本人）
- `/steamwho @用户` / `/在干嘛 @用户`  即时查询 @绑定玩家的 Steam 状态
- `/steam rank [天数]` 查看本群游戏时长排行榜（默认今日，可指定天数）
- `/steam allrank [天数]` 查看所有群游戏时长排行榜（默认今日，可指定天数）
- `/steam rank_on [all|list|test|del]` 管理每日排行榜推送（默认每群独立排行；all=显式使用共享全局排行，list=查看状态，test=即刻推送，del [群号]=删除指定群推送）
- `/steam rs` 清除所有状态并初始化
- `/steam achievement_on` 开启本群Steam成就推送
- `/steam achievement_off` 关闭本群Steam成就推送
- `/steam achievement_blacklist` 查看成就查询黑名单（表格图片，AppID / 游戏名 / 加入时间 / 原因，表格图片一图输出全部条目；别名 `achievement_bl`、`achbl`、`ABL`、`abl`，均需 `/steam` 前缀）
- `/steam achievement_blacklist list text [页码]` 纯文本分页查看（默认第 1 页，每页 20 条）
- `/steam achievement_blacklist names` 批量补全缺失的游戏名（按批查询 Steam 商店，只填空缺、不覆盖已有名称）
- `/steam achievement_blacklist del [AppID]` 删除单条/多条（逗号或空格分隔）
- `/steam achievement_blacklist del all` 清空全部（**不二次确认，慎用**）
- `/steam test_achievement_render [steamid] [gameid] [数量]` 测试成就图片渲染
- `/steam test_game_start_render [steamid] [gameid]` 测试开始游戏图片渲染
- `/steam清除缓存` 清除所有头像、封面图等图片缓存
- `/steam help` 显示所有指令帮助

## 依赖
- 使用 AstrBot 支持的 Python 版本（本候选验证环境使用 Python 3.12）
- AstrBot >= 4.24.2
- 运行依赖见 `requirements.txt`；Pillow >= 9.5, < 14，与 AstrBot 4.29+ 内置的 Pillow 13 兼容

问题反馈请使用[项目 Issues](https://github.com/Maoer233/astrbot_plugin_steam_status_monitor/issues)，依赖问题也可在交流群反馈。提交前请删除密钥、代理认证信息、群号与玩家数据。

### 本地候选验收（开发者）

在独立虚拟环境准备相同版本的 AstrBot 与 `requirements-test.txt`，不要把 pytest 安装到正在使用的 AstrBot 容器。以下命令从项目根目录运行；`<验收目录>` 是源码树外的已存在目录，子目录 `candidate` 必须尚不存在。先记录待测源码，再在**同一快照**完成自动验证；源码发生变化时重新记录并重跑。关键测试默认只使用合成数据和临时生成的测试字体（真实 FreeType 字形，不是生产字体），不连接 Steam、SGDB 或真实群。需要排版对照时，可以显式设置 `STEAM_TEST_FONT` 为可读取并包含所测字形的本地 `.ttf` / `.ttc` / `.otf` 路径；无效字体直接使测试失败，不跳过，也不随包分发。

```text
python -B scripts/build_candidate.py snapshot --output "<验收目录>/tested-source.json"
python -B -m pytest -p no:cacheprovider -q -rs --basetemp "<验收目录>/pytest" tests
```

仅在整体验收通过且得到负责人确认后，才执行本地构建与核验：

```text
python -B scripts/build_candidate.py build --tested-manifest "<验收目录>/tested-source.json" --output-dir "<验收目录>/candidate"
python -B scripts/build_candidate.py verify --tested-manifest "<验收目录>/tested-source.json" --output-dir "<验收目录>/candidate"
```

构建器逐项按白名单打包，不从旧 ZIP 拷贝内容，也不会读取工作区 `config.json`；包内 `config.json` 是新生成的空对象。`source-manifest.json` 保存相对路径、大小及内容 SHA-256；`archive-manifest.json` 保存最终 ZIP 的 SHA-256、成员列表及对应源码清单哈希。测试、预览、生产配置与玩家数据、缓存、旧包以及未核验授权的字体均不入包。核验时保留外部 `tested-source.json` 及测试记录，不用候选目录内的副本替代原始验收基准。这些命令不发布任何文件。

## 🔗 关联项目
📢 **Steam Monitor 独立版**：[@NeP](https://github.com/nep-0) 用 Go 重写的零依赖版本，无需 AstrBot，单文件运行，Web 管理界面，开箱即用。
→ [github.com/nep-0/steam-monitor](https://github.com/nep-0/steam-monitor)

## ⭐ Stars

> 如果本项目对您的生活 / 工作产生了帮助，或者您关注本项目的未来发展，请给项目 Star，这是我维护这个开源项目的动力 ❤️。

## 更新记录
- [V5.0.4（2026/12/31）](https://github.com/Maoer233/astrbot_plugin_steam_status_monitor/releases/tag/v5.0.4)
  - **文案优化**：设置页「超能力词条」的选项、按钮、状态提示与确认框统一为中性、专业的表述（「全年龄词条」「旧版词条」「按需下载」）；同步清理配置提示、README/CHANGELOG 与代码注释。行为与 v5.0.3 相同。
- [V5.0.3（2026/12/31）](https://github.com/Maoer233/astrbot_plugin_steam_status_monitor/releases/tag/v5.0.3)
  - **旧版词条移出发布包**：包内只带全年龄词条 `assets/abilities_all_ages.txt`；`assets/abilities_legacy.txt` 已删除。全年龄词条改用新文件名，不再占用 `assets/abilities.txt` 路径，旧安装的旧词条文件不会被更新覆盖。
  - **老用户升级过渡**：启动时检测旧安装遗留的 `assets/abilities.txt`（旧版哈希）→ 复制到插件数据目录作为本地 legacy 词条并自动继续使用旧版词条（一次性，原文件保留）；新安装默认全年龄。
  - **旧版词条改为独立 Release 手动下载**：WebUI「超能力词条」设置新增「下载旧版词条」按钮，点击并确认后才从 GitHub 独立 Release 资源（tag `wordlist-legacy-v1`）下载并做 SHA-256 校验保存到本地；不点击不联网。
- [V5.0.2（2026/12/31）](https://github.com/Maoer233/astrbot_plugin_steam_status_monitor/releases/tag/v5.0.2)
  - **默认全年龄词条**：重写 `assets/abilities.txt` 为全年龄词条；旧版词条移至 `assets/abilities_legacy.txt`，仅在设置中显式选择 `legacy` 时才读取，默认不会使用。
  - **超能力词条设置（WebUI）**：新增 `superpower_wordlist` 下拉（全年龄 / 旧版 / 自定义，默认全年龄）与 `superpower_custom_words` 词条编辑框，修改后立即生效；自定义留空或旧配置缺键时回退全年龄词条。
  - **移除运行时自动安装**：删除 `ensure_socks_support` 中 `pip install httpx[socks]` 的自动安装分支（V3.1.10 引入）；`socksio` 仍由 `requirements.txt` 的 `httpx[socks]` 声明，缺失时只提示手动安装。
  - **清理发布包**：删除随仓库分发的 Windows 快捷方式 `covers.lnk`（含作者本机路径信息）。
- [V5.0.1（2026/12/26）](https://github.com/Maoer233/astrbot_plugin_steam_status_monitor/releases/tag/v5.0.1)
  - **全局主题与配置安全（PR #73）**
  - 新增 `glass`（毛玻璃极光）全局图片主题，可用 `/steam style glass` 即时开启；默认仍为经典 `classic` 主题（旧配置缺少主题字段时也默认 `classic`）。`enable_presence_image` 默认关闭，上下线图片卡需显式开启。
    - `/steam config` 只显示公开配置摘要；WebUI 的密钥与一般设置分开处理，固定掩码 `******`，保存失败不会报告成功。新增 `ssl_ca_file` 自定义 CA 证书支持（不关闭 TLS 校验）。
    - 重构通知队列、投递与渲染线程池；对 QQ 官方适配器会截断的含下划线群 OpenID 主动投递进行防护。
    - 发布流程改为白名单构建（`scripts/build_candidate.py`），与旧 ZIP 分开核验。
  - **跨群管理、通知偏好、多 Key 轮询与 WebUI（PR #74）**
    - 限制配置回显，修复保存失败误报；统一群会话解析和投递结果检查，排行榜渲染后复核订阅、账号和数据范围。新增本地群备注、群监控开关和最近投递诊断。
    - 变更明细与确认框逐人对照主群和分发群，标出筛选外玩家，突出移除原主群、停止监控和清理绑定的影响。
    - 新增只读监控健康检查和关系备份。恢复先预览、确认并保存恢复前快照，写入失败时回滚。
    - 大列表搜索复用保留的群和玩家行，减少重复头像请求。见[100 × 100 与 300 × 300 离线对比](docs/design/group-page-performance.md)。
    - 状态查询按 Key 独立冷却，新增逐 Key 检测、脱敏统计、轮询诊断、受限手动刷新和可选的管理员私聊提醒。
    - 新增接收群及逐玩家通知偏好，支持跨日静默、分类型开关和恢复继承；自动榜单只按群设置。
    - 群聊管理合并分发、补齐、切主和移除入口，支持逐人调整、撤销和一次确认；文本导入、监控映射和整群删除使用独立批次。
    - 统一主群资格检查和整群清理逻辑，保留其他群订阅；监控关系批量保存，写入失败时报告错误并支持恢复。Shell 迁移逐条记录进度，重载只重试未完成项。
    - 修复纯分发群的群名、玩家状态、排行榜候选和统计；统一推送时间校验及热更新，避免插件设置覆盖每日推送时间。

- [V4.14.0（2026/12/07）](https://github.com/Maoer233/astrbot_plugin_steam_status_monitor/releases/tag/v4.14.0)
  - **纯文本通知（PR #70）**：关闭图片时，成就播报列出成就名，批量入库按页列出游戏名并提示超限省略的数量。
  - **字体回退（Issue #71）**：缺少字体时按请求字号加载默认字体，统一以整数计算布局，避免新版 Pillow 渲染出错。

- V4.13.1（2026/10/29）
  - **修复 AI 游戏库工具报错**：`steam_owned_games` 在 QQ 官方机器人会话中把事件对象当成插件实例，触发 `AttributeError: 'QQOfficialMessageEvent' object has no attribute 'owned_games'`。LLM 工具注册桩已移到入口 `main.py`，确保 AstrBot 按入口模块路径把处理器绑定到插件实例；同时兼容官方机器人链路额外传入的 `event` 关键字参数，不影响自定义协议。

- V4.12.0（2026/10/28）
  - **修复评价摘要全部失效（Issue #65）**：Steam 已将商店旧接口 `/appreviews/<appid>?json=1` 标记废弃，现在对所有 AppID 一律返回 302 跳转到商店首页（跟随重定向只能拿到 HTML），导致新入库卡片的评价区静默缺失、日志报 `UPSTREAM_ERROR`。已迁移至 `IUserReviewsService/GetAppReviews/v1`（免 API Key），评分档位改用 Steam 官方 `review_score` 加权口径，与商店页面文案一致；下架或非法 AppID 返回的空响应按「暂无评价」降级而不是报错。
  - **新配置 `owned_games_notify_style`（Issue #66）**：默认 `auto`，按本轮新增数量自动选择——新增不足 3 款时逐款发富卡（单款时信息最全），达到 3 款及以上自动合并成清单图，避免连续刷屏。也可固定为 `detailed`（始终逐款富卡）或 `compact`（始终合并）。简洁模式顶部显示头像、名称、本轮新增数量与游戏库总数，每行封面缩略图 + 游戏名，超过每页条数自动分页并标注页码，序号跨页连续；不再请求商店详情与双语言评价，封面优先命中本地缓存，显著降低 API 消耗。
  - **新配置**：`owned_games_auto_compact_threshold`（自动切换阈值，默认 3）、`owned_games_compact_page_size`（每页游戏数，默认 8）、`owned_games_compact_max_pages`（单轮最多页数，默认 3）、`owned_games_compact_cover_concurrency`（封面并发，默认 4）。五项均可在 WebUI 设置页修改，也支持 `/steam set` 即时切换。
  - **修复仅图片模式的误判（Issue #66 提到的边界情况）**：超出单轮富卡上限的条目本就不出图，若同时关闭文本推送，旧逻辑会把「本就没有可发送内容」误判为渲染失败并塞进补发队列重试 5 次后丢弃。现在把「主动不渲染」与「渲染失败」区分开，前者按已消费处理，后者保留原有重试语义。
  - **存储兼容**：`owned_games.json` 的待补发记录按 `kind` 分派归一化，旧数据（无 `kind`、含 `card_data`）字段完整保留、落盘字节不变；简洁模式的分页记录可跨重启续发，且失败只补发失败页。

- V4.11.4（2026/10/26）
  - **修复 Pillow 版本冲突（Issue #62）**：依赖上界由 `<13` 放宽至 `<14`，兼容 AstrBot 4.29+ 内置的 Pillow 13，不再因「插件要求降级 / 核心保护拦截」安装失败；已用 Pillow 13.0.0 独立目录覆盖验证全部渲染路径。
  - **新配置 `notify_quiet_hours`（Issue #60）**：静默时段免打扰，格式 `起始小时,结束小时`（整点），支持跨午夜（如 `23,8`）。命中时跳过所有自动播报（开始/结束、上下线、网络波动、新入库、成就、每日排行榜），**轮询与数据统计照常**，且通知直接丢弃、不在静默结束后补发；`0,0` 为关闭（默认）。手动 `/steam rank_on test` 不受影响。
  - **WebUI**：插件自带设置页新增「静默时段」输入框，保存后即时生效。

- V4.11.3（2026/10/19）
  - **新指令 `/steam achievement_blacklist`（管理员）**：查看成就查询黑名单，逐条显示 AppID、游戏名、加入时间与原因；默认渲染为深色单栏表格图片，一张图输出全部条目，另支持 `list text` 纯文本分页、`names` 批量补全缺失游戏名、按 AppID 删除、`del all` 清空。别名 `achievement_bl` / `achbl` / `ABL` / `abl`。
  - **数据升级**：`achievement_blacklist.json` 升级为 v2（含 game_name / added_at / reason / source），首次启动自动迁移并备份 `.bak-v1`；历史条目如实显示「时间未知 / 历史遗留」，并从 `play_records.json`、`session_records.json` 离线回填游戏名。
  - **修复**：消除插件级与 `AchievementMonitor` 两套黑名单集合不同步的问题；「当天失败 10 次」拉黑现在会落盘并在重启后保留。
  - **校验保护**：一次性历史校验跳过 `source=manual` 条目，避免手动拉黑被自动移除。

- V4.11.2（2026/10/19）
  - **启动游戏卡**：新增 `GameId:<id>` 徽标，位于卡片右下角最底部、与版本号上下堆叠，9px Medium 低饱和绿；右下角版本号水印改为 7px Medium 低饱和绿并上移，修复旧版颜色过暗（深色背景上对比度约 1.1:1）导致的看不清问题。
  - **新指令 `/steam BL`（管理员）**：强制黑名单管理。`/steam BL 730,431960` 加入并自动切换为黑名单模式；`/steam BL list` 查看当前模式与名单；`/steam BL del 730` 删除。支持逗号、全角逗号、空格分隔，自动去重与前导零归一化，修改后立即生效，无需重启。
  - **修复**：黑白名单读取现支持全角逗号与空格分隔，并按数值归一化比较，`0730` 与 `730` 不再漏匹配。
  - **文案**：修正 `_conf_schema.json` 中黑白名单两项「修改后重启」的过时说明为「修改后立即生效」。

- V4.11.1（2026/10/19）
  - **用户上下线推送（新功能，默认关闭 / opt-in）**：监控玩家上线/离线时推送「已上线 / 已离线」纯文本通知（`enable_user_online_notify` / `enable_user_offline_notify`，修改后立即生效）。基于轮询快照的 `personastate` 差分实现，与游戏会话状态机解耦；上线推送与同一轮“开始游玩”互斥，避免同一事件打扰两次。
  - **180 秒离线防抖**：检测到离线后先进入 180 秒确认窗，窗口内重新上线不推送；待定状态跨重启保留，重启后由首轮快照确认仍离线才结算。窗口内该玩家的复查轮询自动钳到 60 秒。
  - **多群合并**：同一玩家被多个群监控时，离线待定按 SteamID 全局合并，保留最早检测时间、截止时间与在线时长；后检测的群只刷新观测时间，不覆盖先到群的结果。
  - **检测延迟**：上线/下线依赖轮询快照，通常有 3–30 分钟延迟；离线结算额外叠加 180 秒确认窗。
  - **修复**：多条上线/下线文本合并时缺少换行；启动基线 `skip_push` 误删其他群待定；结算早于本轮快照导致窗口末尾「离线+上线」双推；关闭文本、仅开图片时纯文本 presence 通知无限重试；未 `/steam on` 的群收到离线通知；结算后最多 300 秒才落盘。
  - **清理**：删除玩家、删除群、清空全部 ID、`/steam rs` 时同步清理 presence 运行时状态；联动推送（`push_groups`）共用 `online_since` 作为上线事件去重键。
  - **已知边界**：Steam 隐身（invisible）状态在 API 下表现为离线，无法识别；隐身但正在游戏时不会误报下线。
  - **致谢**：上线/下线推送由社区贡献者 [@Katsukizuki](https://github.com/Katsukizuki) 提交（[PR #59](https://github.com/Maoer233/astrbot_plugin_steam_status_monitor/pull/59)）；发布版将其调整为默认关闭（opt-in），并修正多群合并、重启续期与重复推送等边界问题。

- V4.10.1（2026/10/17）
  - **游戏库新入库播报（新功能，默认关闭）**：独立后台任务默认每 30 分钟（可配）检测被监控玩家 Steam 库新增游戏并播报「新入库」卡片；新玩家首轮只建立基线不播报，重启后自动补播停机期间的新增；`/steam set enable_owned_games_notify true` 可即时开启。
  - **富卡设计**：卡片含玩家头像、头像框、名称、游戏库总数，以及商店页面描述与双语言评价（复用价格查询数据管线与缓存）；商店数据获取失败自动降级为精简卡片；每款新增独立发送一条消息（单轮最多渲染 5 张卡片，超出仅文本列出）。
  - **轻量存储**：仅存 appid 集合与必要元数据（`owned_games.json`），单文件一轮一次原子写，无逐玩家重复写放大；游戏名与封面按需懒加载并复用本地缓存，不重复落盘。
  - **稳健性**：「游戏详情」私密返回不误判空库；免费周末等抖动用 grace 窗口抑制；失败播报按会话粒度持久化补发、重启可续播；HTTP 429 全局退避 + 每日 API 预算保护；与主状态轮询完全解耦，不阻塞 bot 运行。
  - **运行日志**：任务启动摘要（间隔 / 开关 / 已加载玩家数）、每轮同步心跳（含「无新增播报」）、按玩家列出检出明细、播报送达 / 补发回执、限流退避与预算耗尽告警，运行状态可全程从日志追踪。
  - **新指令与新工具**：`/steam syncgames [now]`（管理员）、`/steam mygames [关键词]`（成员）、AI 工具 `steam_owned_games`（仅允许查询发送者本人绑定）、测试命令 `/steam test_owned_render [steamid] [appid] [plain]`。
  - **新功能**（用户平均活跃热度图）：热力图页新增按钮，点击后按 10 分钟粒度展示 144 个时段的平均同时游戏人数（柱）+ 单日峰值（折线）双 Y 轴；自然日 00:00–23:50 对齐、同人同时段去重，周期自动截到最近 90 天（会话记录保留期），仅统计已结束的游戏会话。
  - **优化**（甘特图）：按自然日分栏 + 日期/星期标签（修复 7/30 天视图 X 轴只显示时分、日期混淆的问题）、今天列高亮、圆角会话条与 6px 最小宽度、图例按总时长 Top10 +「其他」并支持点击筛选、顶部概览与深色缩放条。
  - **修复**（顺带）：主群状态晋升时迁移后清理原主群残留状态并强制落盘；补齐提交 39c5b49 引入后从未通过的 4 个晋升状态迁移测试，并将 1 条过时测试更新为晋升语义。
  - **修复**（排行榜图片）：修复 30 天数据下排行榜图片报 `x1 must be greater than or equal to x0` 的问题——分段进度条改为最大余数法分配像素，保证每段非负且总和恰为可用宽度；每位玩家最多展示 Top15 款游戏（其余合并为「其他」），避免超长卡片与内存峰值。
  - **修复**（WebUI 时长显示）：热力图「累计活跃 / 当日累计 / 贡献玩家 / 周期排行」、仪表盘热门游戏、甘特图会话提示、个人页日历与游戏占比提示统一改为「小时 + 整数分钟」显示，消除浮点长尾（如 `3222 小时 0.949999999534339 分钟` → `3222 小时 1 分钟`、`49 小时 2.88999999998727 分钟` → `49 小时 3 分钟`）；后端统计接口的分钟字段统一保留 2 位小数，防止历史数据浮点尾数外泄到未来页面。
  - **致谢**：本功能设计思路参考社区 fork（AdrokEe/astrbot_plugin_steam_status_monitor），实现已重写并修正其写放大、隐私误判、任务静默退出等问题。

- V4.9.3（2026/10/15）
  - **成就播报精简**：移除成就通知文字中的成就名，仅保留播报前缀与成就图片，使群消息展示更清爽。

- V4.9.2（2026/09/29）
  - **图片裁剪异步化**：`crop_image_auto` 的远端图片下载改为 httpx 异步（`fetch_image`），移除同步 `requests` 依赖（`requirements.txt` 同步移除），避免阻塞事件循环。
  - **日志 fallback 去 logging**：脱离 AstrBot 的测试环境改用不依赖 `logging` 的轻量 fallback（默认静默），不再自行创建 `logging` logger。
  - **SOCKS 自动安装说明**：为 `ensure_socks_support` 补充审计说明（socksio 来自 requirements 的 `httpx[socks]`、仅 socks 代理触发、失败不影响运行）。

- V4.9.1（2026/09/29）
  - **数据目录合规**：插件持久化数据统一到 AstrBot 规范的 `data/plugin_data/<plugin_name>/`（原为 `data/steam_status_monitor/`）；字体包与全部数据文件随之迁移。
  - **历史数据自动迁移**：老用户升级后首次启动自动迁移一次（复制旧目录数据到新目录、旧目录保留作备份），数据不丢失、重复启动不重复迁移。
  - **日志合规**：所有模块统一经 `astrbot.api` 输出日志（`shared.logging`），不再自行创建 `logging` logger。

- V4.9.0（2026/09/27）
  - **价格查询重构**：拆分价格卡查询编排；复用 ITAD / Steam Store 网络连接池，合并重复请求并加 TTL 缓存；限制区域回退预算、固定搜索关联与去重边界，查询更快更稳。
  - **价格查询边界**：主货币补上台币，非法主货币/对比区回退默认可查询区；区分“搜索失败/限流/鉴权失败”与“未找到游戏”，候选 3 分钟过期。
  - **锁区回退**：国区无价时继续查港、台、日、美，卡片标明实际命中区，不再把回退价当主区可购买价。
  - **价格详情修复**：Steam 把 `appdetails` 挂在另一个商品 ID 时按原 AppID 找回，修复商店详情丢失导致的「暂无价格 / 发行日期未知」。
  - **成就与多群通知**：完善成就推送与多群通知；新增主群状态晋升机制。
  - **Web 管理界面**：支持获取并显示 QQ 官方机器人群名称。
  - 本版本汇总 V4.8.3–V4.8.5 的全部修复与改进。

- V4.8.5（2026/09/27）
  - **价格详情**：Steam 商店有时把 `appdetails` 挂在另一个商品 ID 上，同时在 `steam_appid` 保留原 AppID。旧解析只按请求 ID 取键，会把有价格的详情当成未找到，卡片退回「暂无价格 / 发行日期未知」。现按原 AppID 找回详情，价格、发行日期和开发商恢复正常。
- V4.8.4（2026/09/27）
  - **价格查询**：主货币补上台币；非法主货币和对比区会回退到默认可查询区，不再静默查错区。
  - **锁区回退**：国区无价时继续查港、台、日、美，卡片标明实际命中区，不再把回退价展示成主区可购买价。
  - **失败提示**：搜索超时、限流、鉴权失败和上游异常不再伪装成“未找到游戏”。候选 3 分钟过期，过期后需重新查询。
  - **查询稳定性**：同一次查询复用网络连接和进行中的请求；核心价格超时不再被对比区或评价拖死。
- V4.8.2
  - **QQ 官方机器人监控**：`/steam on`、`/steam addid`、排行榜推送和 WebUI 加群不再只认纯数字群号。官方机器人群 OpenID 可作为监控键；主动推送保留完整 OpenID 会话，不再按下划线拆成数字 `session_id`。
  - **多群主子路由**：子群 `/steam addid` 或 `/steam push_group` 会登记本群投递会话；主群状态变化可推到官方机器人群 OpenID 联动群。子群没有会话时仍只推主群。
  - **官方机器人指令**：`/steam addid @用户`、`/steamwho`、`/在干嘛` 可解析用户 OpenID；`/steam rank_on del` 删除推送时保留 OpenID 大小写。`/steam list` 使用传入的群 OpenID，不再只从事件里重取群号。
- V4.8.1
  - **热重载重复推送**：AstrBot 只调用入口类自身 `__dict__` 里的 `terminate`。V4.8.0 把实现拆到父类后，商店升级/热重载不会取消旧轮询，导致同一状态推送两条。在 `Main` 上转发 `terminate`，并等待已取消的后台任务结束。
- V4.8.0（2026/09/13）
  - **命令层拆分**：价格查询、排行记账、名单/绑定/推送路由、监控启停先进入 application 服务；AstrBot 胶水收到 `src/presentation/commands/`。插件主体只留组合根与命令注册桩，不再承载区价循环、时长聚合或裁图辅助。对外指令、权限和持久化格式不变。详见 `REFACTORING.md` 第 10 节。
  - **并发安全修复**（#51，感谢 @OLRainM）：为 `SessionService` 添加 per-player `asyncio.Lock`，修复游玩时长通知消息重复问题。根因是 `tick_due` 和 `handle` 缺少并发保护，主轮询和 Steam API 超时期间的 tick 可能同时处理同一会话，导致多次添加结束通知。`tick_due` 改为 async 方法，在锁内双重检查会话状态，确保操作串行化。
  - **测试修复**：添加 `pytest-asyncio` 依赖并跳过字体缺失测试，删除空的 `log_export.py`。最终测试：193 passed, 3 skipped。

- V4.7.3（2026/09/10）
  - **成就黑名单修复**：区分“获取失败”与“游戏无成就”——仅在 Steam 返回 `no stats`（游戏本身无成就统计）时才拉黑并跳过轮询；网络失败（超时/5xx/429）不再拉黑，按正常间隔继续轮询；`success=true` 即使成就描述为空或 0 解锁也视为成功，不再误判。
  - **历史误拉黑自动清理**：首次启动用全局成就接口校验历史黑名单，游戏本身有成就的（历史误拉黑）自动移出，真正无成就的保留（仅执行一次）。

- V4.7.2（2026/09/10）
  - **价格搜索修复**（#50，感谢 @OLRainM）：避免中文商店名把游戏本体排到 DLC 后面。
  - **商店锁区/年龄墙**（#50，感谢 @OLRainM）：国区锁区后回退港台日美并按实区标价；绕过年龄限制页，锁区商店链接后加以标注；appids 放入 appdetails 查询参数。

- V4.7.1（2026/09/10）
  - **价格卡片修复**：地区对比行无折扣时不再显示划线原价；有折扣时折扣标签移至划线原价之前，与主价格区显示顺序一致。

- V4.7.0（2026/09/10）
  - **价格主货币**：新增价格主货币配置（默认 CNY），支持 JPY/USD/EUR 等全部汇率表货币；主货币决定查询区（如 JPY→日区），卡片价格与对比区统一按主货币显示与折算（感谢 @CtrlcvsNya 跨区价格建议）。
  - **链接查价**：`/steam price`、`/steam px` 支持直接输入 Steam 商店链接查价（自动解析 appid）。
  - **价格口径修复**：当前价与折扣只取 Steam 店铺在售价，不再把第三方商店折扣误当 Steam 折扣；无折扣时不显示划线原价；汇率表更新至 2026-09-10。
  - **修复**（#49，感谢 @Reality582）：成就图标下载支持系统代理（aiohttp trust_env），代理网络下图标可正常加载。
  - **修复**：网络波动提示遵守游戏黑/白名单过滤。

- V4.6.0（2026/09/09）
  - **修复**（#48，感谢 @OLRainM）：避免 Steam 状态查询超时把轮询与通知渲染拖死。
  - **功能新增**：Steam 好友列表风格卡片顶部（头像与名称）改为显示**触发指令者**的 QQ 头像与 QQ 昵称（仅 `enable_steam_style` 开启时生效）；取不到触发者时回退为默认占位头像与“Steam 状态监控”。
  - 覆盖指令：`/steam list`、`/steam alllist`、`/steamwho`（/在干嘛）。

- V4.5.7（2026/09/09）
  - **修复**：ITAD 游戏搜索匹配——修复带 `®`/`™` 符号游戏因 Steam 与 ITAD 编码差异导致匹配失败、史低取不到的问题。
  - **史低口径**：史低只取 Steam 店铺的历史最低价与折扣（如 `史低 ¥21.6 -85%`），不再把其他店铺史低当作史低；史低旁新增折扣标签。
  - **功能新增**：史低下新增“其它”行，显示当前 `price_region` 口径下非 Steam 最低在售价，如 `¥21.6 -85% (Epic Game Store)`，折扣为绿色标签、店名以迷你灰色文字显示。

- V4.5.6（2026/09/05）
  - **修复**（#47，感谢 @OLRainM）：删除 SteamID 后停止空群轮询；排行榜统计包含联动推送（push_group）用户。

- V4.5.5（2026/09/05）
  - **价格查询**：新增香港（HK）地区，支持 HK 区价格对比与港币折算（汇率 HKD→CNY≈0.8582），地区名显示“港区”。

- V4.5.4（2026/09/05）
  - **修复**：`/steam list` 状态识别不完整。此前 `/steam list` 中处于“忙碌 / 离开 / 打盹”的玩家会被错误地显示为“在线”；现已与 `/steam alllist` 保持一致，能正确区分“在线 / 忙碌 / 离开 / 打盹”四种状态，并显示对应的状态文字与配色。
  - **修复**：排行榜游戏名回归显示英文。游戏时长排行榜中的游戏名在后续版本退化为英文（如 `Infinity Nikki`），而 4.3.0 之前显示的是正确中文名（如 `无限暖暖`）。现已确保排行榜图片中的游戏名优先取自 Steam 商店中文名（`l=schinese`），并兼容插件重启 / 缓存异常导致的英文名残留，保证显示中文名。

- V4.5.2（2026/09/04）
  - **价格修复**：修正查价命令参数剥离，并过滤无关的 Steam 搜索结果；补充 Price 功能说明与示意图。

- V4.5.1（2026/09/04）
  - **修复**：结束游戏时成就延迟补偿（5 分钟冗余对比）此前因提前清空成就快照而失效，导致最后几分钟解锁的成就可能漏通知；现改为在结束瞬间捕获旧成就快照作为对比基准，并校验 key 未被新会话占用，避免重开同游戏 / 快速切回时误清新局数据。

- V4.5.0（2026/09/04）
  - **字体资源包**（#42，#43，感谢 @OLRainM）：商店包改为运行时下载 CJK 字体，主包体积大幅减小；新增 `src/infrastructure/fonts/pack_service.py`、`src/shared/fonts.py` 与 `assets/fonts/manifest.json`；字体下载优先走国内镜像，并按文件名报告缺字；从仓库跟踪中移除字体设计文档。
  - **成就图标**：成就图标下载失败时回退 `unknown_avatar` 占位，并增强下载健壮性（备选域名 / 灰图回退 / 失败日志）。
  - **列表封面**：修复 `/steam list`、`/steam alllist` 等列表类封面缺失——补传 SGDB `api_key`、`appid`、`api_base`。
  - **会话修复**：阻止插件重启时复活旧版会话。
  - **网络波动文案**：网络波动通知更新为“在游玩 游戏名 时重启游戏/网络波动了”。

- V4.4.4（2026/09/04）
  - **优化**：开始游戏卡片右上角玩家人数不再与玩家名重叠（玩家人数字体减小、顶部间距调整）。

- V4.4.2（2026/09/03）
  - **修复**：恢复会话重构后黑白名单（`game_filter_mode` / `game_filter_ids`）对开始 / 结束游戏播报的过滤效果。

- V4.4.1（2026/09/03）
  - **修复**：好评率“全部评测”改用 Steam 商店 `appreviews` 接口的 `language=all` 口径（此前缺省只统计英文子集，导致好评率与数量同商店页不符）；并补充“多半差评”评分档位与配色。

- V4.4.0（2026/09/03）
  - **会话重构**（#41，感谢 @OLRainM）：用 `SessionService` 独占一局游戏的开始/确认退出/关闭；检测循环只投递状态快照。切游戏立即结算上一局；同一游戏 180 秒内假退出才进入确认退出，到期由主轮询 `tick_due` 关闭。运行时不再持有 pending / delayed task / `start_play_times`。
  - **结束卡长名**：长游戏名按开始卡策略拉长画布并换行，保留「结束游戏」文案。
  - **无效 QQ 会话**：发送前过滤空群号和 `GroupMessage:0_`；加载时丢弃脏数据；私聊 / WebUI 禁止再写入无效群号，避免 `缺少有效的数字 session_id`。
  - **监控开关落盘**：`/steam on` / `/steam off` / 成就开关写入 `group_switches.json`。关闭的群不再轮询、不再接收开始/结束卡，跨群联动也会跳过已关闭的群。
  - **超时不堵结束卡**：Steam 批量查询超时期间继续结算到期会话并立刻 flush，结束通知不再攒到下次开局才发出。
  - **日志**：网络超时等 `str()` 为空的异常会打出类型名（如 `ConnectTimeout`），避免日志只剩空冒号。
  - **新指令**：新增 `/steam px <游戏名>`（price 快捷版），无需回复序号，直接返回第一条匹配游戏的价格。
  - **卡片优化**：开始卡 / 结束卡宽度逻辑统一（玩家人数、时间作为右上角叠标不再撑宽画布）；结束卡改为「玩家名 / 结束游戏 / 游戏名」三行布局。
  - **价格卡片**：好评率支持「全部评测 / 中文评测」双口径（源自 Steam 商店官方接口），按褒贬分级配色并表格化排版。

- V4.3.0（2026/08/30）
  - **价格查询**：接入 ITAD 价格查询并完善 Steam 游戏详情卡片（评价/商店/地区/价格），支持多区域价格对比与币种渲染（#39，感谢 @OLRainM）
  - **价格修复**：修复 `/steam price <游戏名> <数字>` 参数截断（尾部数字被吞，参考 steam_shop_price 插件做法）；对比区价格改用 Steam 商店各区价（`cc=<国家>`）并统一折算人民币；更新汇率表（open.er-api + frankfurter 双源交叉核验）；地区名显示优化（乌区/俄区/美区等）；对比区样式及原价删除线调整；LLM 翻译游戏名时剥离推理思考内容
  - **WebUI 优化**：价格查询地区与对比地区改为下拉选项（`price_region` / `price_compare_regions`）
  - **通知与架构**：按会话幂等去重避免重复通知，候选游戏序号支持群聊/私聊，监控模块化拆分与候选序号监听等（#39，感谢 @OLRainM）

- 2026/08/29 开发更新
  - **版本修复**：发布 V4.2.0，修复 `/steam addid` 对已在监控中的 SteamID 无法补充备注或绑定的问题；现在支持通过 `@用户 备注` 或仅备注更新已有玩家信息。
  - **架构重构**：完成监控模块模块化拆分，分离监控管理、通知追踪、状态变更和分发路由职责，补充后台管理接口、统计逻辑及单元测试，降低主插件复杂度并改善跨群处理一致性。
  - **功能新增**：接入 ITAD 价格查询，完善 Steam 游戏详情卡片，增加评价、商店、地区和价格信息展示，并支持 CN、RU 区域价格摘要及对应币种渲染。
  - **通知修复**：按目标会话、Steam 用户、游戏、事件类型和事件时间进行幂等去重，避免同一状态事件经多个来源群路由后重复通知。
  - **交互修复**：移除不兼容的 `steam_first` 参数；候选游戏序号监听覆盖群聊和私聊，按会话隔离候选缓存，命中后阻止消息继续进入 LLM 处理。
  - **渲染修复**：统一价格查询与游戏详情渲染接口，修复传入 `region_prices` 时价格详情卡片渲染失败的问题。

- V4.2.0（2026/08/28）
  - **Bug 修复**：修复 `/steam addid` 添加已在监控中的 SteamID 时无法补充备注/绑定的问题；现在可对已监控玩家更新备注（支持 `@用户 备注` 及仅备注两种方式），列表/排行显示名同步生效

- V4.1.0（2026/08/28）
  - **功能新增**：支持设置反向代理（#38，感谢 @nep-0），新增 `steam_api_base` / `steam_store_base` / `sgdb_api_base` 三个代理地址配置项，可分别代理 Steam Web API、Steam 商店与 SteamGridDB，留空使用官方地址

- V4.0.0（2026/08/28）
  - **重大重构**：核心逻辑深度模块化拆分（#37，感谢 @OLRainM），steam_status_monitor.py 由单体拆分为 src/application/services/ 职责模块（监控/轮询/状态变更/成就/通知/QQ 菜单管理），新增 src/domain/monitoring/ 领域层（polling/state/transitions）；新增单元测试（分发列表路由回归、通知虚构 SteamID）
  - **Bug 修复**：防止跨群重复监控同一 SteamID 并自动转为推送群；完善分发路由与群组清理，避免主群与联动群重复投递；修复长玩家名称图片布局

- V3.4.0（2026/08/24）
  - **重大重构**：插件主体拆分为 src/ 分层结构（application/domain/infrastructure/presentation/shared），根入口 main.py 保持兼容；新增 QQ 官方机器人适配与后台指令面板（qq_official_* / qq_menu_*）；WebUI 管理接口性能优化（TTL 缓存/同键并发合并/缓存失效）
  - **Bug 修复**：修复初始化时跨群同一 SteamID 状态基线不一致；成就 API 地址改为可配置端点（steam_api_base）
  - **功能新增**：新增 Steam 官方 library_capsule_2x 高清竖版封面获取（SGDB 兜底）；初始化轮询改为批量查询 + status_override，减少重复 API 调用
  - **功能新增**：/steam list、/steam alllist、/steamwho 新增 Steam 好友列表风格渲染（enable_steam_style，默认关闭保持 V3.3.3 原卡片风格）
  - **功能优化**：重启后跳过插件停止期间遗留变化的陈旧播报（基于 states.json 写入时间判断，阈值 60 分钟）；logo 归位插件根目录

- V3.3.3（2026/07/30）
  - **功能新增**：新增网络波动通知开关（enable_network_fluctuation_notify），可单独关闭网络波动文本提醒
  - **功能新增**：开始游戏渲染图片右下角添加版本号水印（淡色小字）

- V3.3.2（2026/07/29）
  - **Bug 修复**：成就渲染 total_height 为浮点数导致 TypeError；修复为强制 int 转换

- V3.3.1（2026/07/28）
  - **Bug 修复**：WebUI 群聊管理添加玩家时，好友码和链接被拒绝；改用 resolve_steam_input 统一解析

- V3.3.0（2026/07/28）
  - **Bug 修复**：免费游戏（如 Apex Legends）开始游戏通知中游玩时长显示"缺省"，修复 GetOwnedGames API 缺少 include_played_free_games 参数
  - **文档优化**：优化 README 绑定机制说明，明确 @用户 绑定方式，修正命令前缀描述

- V3.2.7（2026/07/24）
  - **群聊管理聚合**：群详情表格增加绑定(@)/备注列，添加SteamID时支持同时绑定QQ
  - **批量导入**：新增"批量导入"按钮，支持空格分隔格式（SteamID/链接 @用户 备注），每行一条

- V3.2.6（2026/07/24）
  - **Bug 修复**：甘特图数据源重复叠加导致出现幽灵时间段（session_records 和 play_records 同时存在时重复渲染）

- V3.2.5（2026/07/24）
  - **通知开关优化**：新增 `enable_game_start_notify` 配置项，关闭后不发送开始游戏通知但仍记录时长
  - **addid 自动启用监控**：`/steam addid` 后自动启动监控，无需额外 `/steam on`
  - **WebUI 自动投递**：WebUI 添加的群首次收到消息时自动补全通知目标

- V3.2.4（2026/07/24）
  - **内置 WebUI**：外置 aiohttp 管理站迁移为 AstrBot Plugin Pages，复用 Dashboard 登录鉴权，不再监听独立端口
  - **分群每日榜单**：默认按每个目标群的监控成员分别聚合、渲染和推送，单群无记录或失败不影响其他群
  - **推送范围语义**：管理页明确区分"接收群聊"和"榜单内容范围"，全局榜单仅在显式选择时启用

- V3.2.3（2026/07/23）
  - **权限系统迁移 (by LitChi-bit)**：回退 AstrBot 原生逐指令 `admin/member` 权限，移除插件内部 `permission_level`
  - **WebUI 权限管理 (by LitChi-bit)**：新增"指令权限"逐条配置，直接同步 AstrBot 框架持久化配置与运行时权限
  - **权限提示优化**：框架权限不足提示改为 WebUI 操作引导

- V3.2.1（2026/07/16）
  - **WebUI 管理后台（Beta）**：基于 aiohttp 的嵌入式管理页面，支持仪表盘、甘特图、热力图、群聊管理、绑定管理、每日推送设置
  - **仪表盘**：展示监控统计、玩家排行榜、热门游戏饼图、在线玩家卡片（状态色标识、封面提色）
  - **甘特图**：展示游戏时间窗口，支持今天/昨天/7天/30天切换
  - **热力图**：团队贡献日历（GitHub 风格）和个人详情页，含游戏占比分析
  - **群聊管理**：增删群聊、增删 SteamID、状态展示
  - **运行诊断**：一键测试 Steam API / Steam Store / SGDB 连通性
  - **Gantt 数据源优化**：优先使用 session_records 真实时间戳，回退按 1:1 分钟映射
  - **新增依赖**：`aiohttp>=3.9.0`（Web 服务器）

- V3.1.16（2026/07/15）
  - **Bug 修复**：修复旧版 start_play_times 数据格式不兼容导致轮询崩溃（int → dict 自动迁移）

- V3.1.15（2026/07/13）
  - **功能改进**：alllist 支持 img/text 双模式输出，卡片叠加状态色渐变，修复 personastate 状态识别（区分在线/忙碌/离开/打盹），头像框默认缓存 30 天

- V3.1.14（2026/07/13）
  - **功能改进**：统一权限系统，移除 AstrBot 框架层 ADMIN 权限装饰器，所有指令改用插件内部 permission_level 控制

- V3.1.13（2026/07/09）
  - **Bug 修复**：定时排行榜推送在主轮询无玩家到点时被跳过，导致推送失效

- V3.1.12（2026/07/08）
  - **QQ-SteamID 绑定系统**：addid 支持 @用户 [备注名]，绑定即监控
  - **自定义备注名**：所有推送通知、list、rank、alllist、/在干嘛 图片优先显示备注
  - **新增指令**：/steamwho @用户 / /在干嘛 @用户 即时查询单人 Steam 状态
  - **delid/openbox 支持多格式**：好友码、链接均可

- V3.1.11（2026/07/07）
  - **封面降级优化**：竖版封面缺失时叠加横版 header_image，永久缓存
  - **排行榜视觉优化**：进度条改为 Top1 满格基准，显示百分比对比，总时长金色
  - **游戏过滤**：黑白名单模式（全部/白名单/黑名单），按 gameid 过滤

- V3.1.10（2026/07/06）
  - **Bug 修复**：修复 WebUI 保存配置时 smart_poll_intervals 类型校验失败（list vs string），init 阶段强制归一化为逗号分隔字符串
  - **代理增强**：SOCKS5 代理自动安装 socksio 依赖（pip install httpx[socks]），安装失败则打印清晰指引
  - **代理增强**：fetch_player_status / fetch_player_statuses_batch 异常处理加固，try 包裹 async with httpx.AsyncClient，防止 context manager 异常穿透到主轮询
  - **依赖更新**：requirements.txt httpx → httpx[socks]

- V3.1.9（2026/07/06）
  - **Bug 修复**：Steam API 返回非 dict 错误响应（如 x-eresult: 84）时不再崩溃，改为优雅降级并输出诊断日志
  - **Bug 修复**：addid 分隔符从 [,.\s] 改为仅中英文逗号，避免 URL 中的 . 被错误截断
  - **Bug 修复**：ResolveVanityURL 同样加 isinstance 守卫，防止异常响应导致崩溃
  - **指令优化**：README 更新 rank_on 统一用法，移除已废弃的 rank_off

- V3.1.8（2026/07/05）
  - **指令增强**：/steam delid 支持跨群删除（私聊传群号），退群也能清理监控

- V3.1.7（2026/07/05）
  - **Bug 修复**：重启插件后不再重复播报开始/结束游戏通知（初始化静默建立状态基线）
  - **Bug 修复**：移除持久化加载时错误的 gameid 清除逻辑，消除重启误判

- V3.1.6（2026/07/05）
  - **性能优化**：主轮询跨群合并批量查询，N个群从N次API调用降为1次（自动去重）

- V3.1.5（2026/07/05）
  - **Bug 修复**：定时排行榜推送 (rank_on / rank_on all) 目标群为空导致无推送
  - **新增配置**：排行榜推送时间可自定义（rank_push_hour / rank_push_minute，默认 8:30）
  - **指令优化**：/steam rank_on 整合 list（查看状态）/ test（即刻推送）/ del（删除推送）

- V3.1.4（2026/07/05）
  - **性能优化**：steam_list / steam_alllist / steam_on 初始化全部改用批量查询接口，大幅减少 API 调用次数

- V3.1.2（2026/07/04）
  - **Bug 修复**：排行榜 (rank/allrank) 封面获取日期键与数据聚合对齐，修复封面不显示
  - **Bug 修复**：排行榜 (rank/allrank) 新增 Steam 头像框渲染
  - **Bug 修复**：玩家切换游戏时，上一款游戏游玩时长不再丢失

- V3.1.1（2026/07/04）
  - **新增头像框显示**：开始游戏/结束游戏/list/rank 图片均支持显示 Steam 头像框
  - **缓存配置化**：头像/头像框/封面缓存时间可在 WebUI 配置，默认头像1天/头像框7天/封面永不
  - **alllist图片渲染**： steam alllist 改为图片渲染
  - **权限分级**：新增 permission_level 配置（1=管理员限定 2=查询指令放开 3=开关+添加ID放开）


- V3.1.0（2026/07/04）
  - **排行榜功能**：新增游戏时长排行榜，支持 `steam rank` 本群排行和 `steam allrank` 所有群排行
  - 参数由 week/month 改为任意数字天数（如 `steam rank 15`），默认返回当天
  - 每天凌晨 4:00 为天分界点，定时播报默认早上 8:30 推送昨日排行榜
  - `steam rank_on` / `steam rank_off` 开启/关闭每群排行榜自动推送
  - 修复重启插件后已通知过的退出记录重复推送的问题

- V3.0.0（2026/07/03）重大更新
  - **性能与稳定性大幅优化**：采用 Steam 官方批量查询接口（单次最多 100 个 ID），大幅降低 API 调用次数，从根本上避免触发 Steam 限流（HTTP 429 / x-eresult: 84）及 IP 被封禁；批量失败时自动降级为单查，保证可用性
  - **轮询架构重构**：重写全局轮询循环，按动态到点查询 + 异常隔离（`return_exceptions=True`），修复在线玩家不再轮询、离线玩家轮询间隔越来越长的问题
  - **WebUI 卡顿修复**：引入持久化数据脏标志 + 节流写盘（默认 300 秒一次），避免高频写盘拖慢 AstrBot 主进程与 WebUI
  - **退出推送修复**：新增延迟退出检查与去重机制（`_pending_quit_tasks`），修复同一玩家同一游戏在短时间内重复触发退出通知的问题；优化推送会话管理，修复 `未设置推送会话，无法发送消息` 错误
  - **多种 ID 输入格式**：`addid` 现支持 SteamID64、个人资料链接、自定义 vanity URL（自动调用 ResolveVanityURL 解析）、`s.team` 短链、8 位好友码
  - **通知开关精细化**：新增 `enable_game_end_notify`（可单独关闭游戏结束通知）、`notify_send_image` / `notify_send_text`（图片/文本推送可独立控制）
  - **配置项开放**：`max_group_size`（单群最大监控人数）由硬编码改为可配置项，方便大群 / 粉丝群使用
  - **网络代理支持**：新增 `enable_proxy` / `proxy_url` 配置项，支持 http / https / socks5 代理（来自社区 PR）
  - **字体自动管理**：启动时自动检测并加载插件 `fonts` 目录下的 NotoSansHans 系列字体，缓存到数据目录，渲染更稳定
  - **成就系统优化**：新增 `enable_achievement_poll` 开关，获取成就失败的游戏自动加入黑名单跳过轮询
  - **游戏名中文化**：优先通过 Steam 商店 API 获取游戏中文名，无则回退英文名
- V2.2.0
  添加了缺失的封面的图片显示
  添加了新功能，可以将已经轮询中账号，联动推送到多个副群（适用于多个粉丝群的情况）

## 贡献者

感谢以下社区贡献者（V3.4.0）：

- [@OLRainM](https://github.com/OLRainM)：模块化重构、QQ 官方机器人适配、WebUI 管理接口性能优化
- [@e-legy](https://github.com/e-legy)：跨群状态基线修复、Steam 官方高清竖版封面获取
- [@guairenwei](https://github.com/guairenwei)：Steam 好友列表风格渲染
