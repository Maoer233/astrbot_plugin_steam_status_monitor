# v4.15.0 版本更新说明

本次更新围绕**全局毛玻璃视觉主题（`glass`）**、**配置与密钥脱敏加固**、**主动推送兼容边界与队列稳健性**以及**字体合规与白名单打包体系**四条主线展开，无需迁移历史监控数据即可平滑升级。

## ✨ 新增功能与视觉升级

- **全局毛玻璃极光主题（`glass`，默认启用）**
  - 新增 `glass` 全局图片渲染主题，全面覆盖开始游戏、结束游戏、价格与游戏详情、玩家状态列表（`list` / `alllist` / `steamwho`）、游戏时长排行榜、新入库富卡、新入库合并清单以及成就黑名单表格。
  - 旧配置缺少 `image_render_style` 字段时默认采用 `glass`；习惯旧版界面的用户可随时切回 `classic`（经典原版）。
- **主题即时切换指令 `/steam style`**
  - 新增管理员指令 `/steam style [glass|classic]`，支持查看当前主题或免重启即时切换全局卡片风格；WebUI 设置页保存后同样即时生效。
  - 明确 `enable_steam_style` 作用域：仅在 `classic` 主题下控制「Steam 好友列表风格」与「V3 经典卡片」的切换；`glass` 主题下统一使用毛玻璃列表卡片。
- **上下线通知毛玻璃图片卡片（`enable_presence_image`）**
  - 新增 `presence` 卡片渲染器与 `enable_presence_image` 配置项（默认 `false`，需手动开启）。在 `glass` 主题且开启 `notify_send_image` 时，玩家上线/下线通知可发送毛玻璃状态卡片；未开启时保持升级前的纯文本推送，不改变既有用户的上下线通知行为。
  - 切换至 `classic` 主题时上下线恢复为纯文本推送（需开启文本发送），但不会清空已保存的图片偏好，切回 `glass` 后自动恢复。
- **自定义 CA 证书支持（`ssl_ca_file`）**
  - 新增 `ssl_ca_file` 配置项，支持指定宿主环境内 PEM 格式 CA 证书绝对路径，在不关闭 TLS 校验的前提下兼容企业网关或自签证书环境。

## 🔒 配置保密与安全加固

- **`/steam config` 输出脱敏**：新增配置公开策略（`config_policy`），`/steam config` 仅展示可公开的配置摘要，不再返回 API Key、机器人密钥、代理认证信息或内部会话路由。
- **WebUI 密钥隔离与保存校验**：拆分敏感凭据与普通设置的更新流程（`settings_update`）；QQ 官方机器人密钥读取时统一回显固定掩码 `******`（不含尾缀），省略或原样提交掩码自动保留原密钥；配置校验失败或落盘异常时严格返回错误，不再误报保存成功。

## 🛠️ 稳定性与兼容性修复

- **QQ 官方适配器含下划线群 OpenID 保护**：AstrBot `4.29.4` / `4.30.3` 的 `qq_official`（WebSocket 与 Webhook）适配器在主动发送时会截断含下划线（`_`）的群 OpenID。为防止误投或投递异常，插件主动跳过向此类目标发送主动推送（包括状态变更、成就播报与每日排行榜）。
- **通知队列与恢复边界收敛**：重构 `notification_queue`、`notification_tracking` 与 `polling_tracking`，收敛失败重试与去重逻辑；明确普通通知重试不跨重启保留，平台侧超时不承诺恰好一次送达。
- **渲染工作线程抽离**：新增 `render_worker`、`render_images` 与 `message_images` 统一管理图片渲染执行与渲染预算，降低主事件循环阻塞风险。
- **同步上游 v4.14.0**：纯文本模式下的成就播报和批量入库恢复逐项明细，入库清单标注分页及超限省略数量（PR #70）；缺少字体时按指定字号回退，并将参与布局的字体字号收口为整数，避免 Pillow 渲染异常（Issue #71）。

## 📦 字体合规与工程化构建

- **字体再分发合规与清理边界**：因 HarmonyOS Sans SC 二进制文件的再分发授权未经核验，发布包不再内置字体二进制，统一沿用运行时 `assets/fonts/manifest.json` 下载与 SHA-256 校验机制（或使用本地已获授权字体）；`/steam fonts clean` 严格限定仅清理插件数据目录内受管的字体缓存，不触碰程序素材或系统字体。
- **白名单候选构建工具**：新增 `scripts/build_candidate.py`（支持 `snapshot` / `build` / `verify`）与独立测试依赖文件 `requirements-test.txt`，基于已测源码快照按白名单打包并生成 `source-manifest.json` 与 `archive-manifest.json` 双重 SHA-256 清单，杜绝本地配置、玩家数据、测试缓存及未授权字体混入发布包。

## ⚠️ 升级注意事项

- 升级后卡片默认启用 `glass` 毛玻璃主题；如需还原旧版外观，管理员直接执行 `/steam style classic` 或在 WebUI 中将「全局图片渲染主题」设为 `classic` 即可，无需重启 AstrBot。
- 若首次部署且未预装 CJK 字体，启动后插件会在后台自动下载字体包，可用 `/steam fonts` 查看就绪状态。
