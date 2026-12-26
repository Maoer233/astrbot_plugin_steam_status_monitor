# 安装、升级与发布兼容验证

本说明面向维护者。日常操作见[监控管理与迁移指南](monitor-management.md)。

## 复跑方法

使用独立的测试目录和空的 AstrBot 数据目录，勿指向运行中的机器人。安装仓库依赖、pytest 和带 Plugin Pages 的 AstrBot。字体测试需提前按 `assets/fonts/manifest.json` 准备字体并核对摘要。浏览器测试使用 Node.js 22 或更新版本和本机 Chrome，末参数为 Chrome 可执行文件路径。

```sh
python -B -m pytest -q tests
node --test tests/unit/group-editor.test.js tests/unit/group-draft.test.js tests/unit/notification-bridge.test.js
node tests/integration/group-page.browser.js "<chrome>"
node tests/integration/group-page.benchmark.js "<chrome>"
python scripts/compat_candidate.py --check
```

- [安装与迁移](../tests/integration/test_monitor_upgrade.py)：空目录连续启动、已有主群和分发关系升级、迁移保存失败后重试、官方 OpenID 与跨账号冲突。另见 [Shell 迁移与管理回归](../tests/unit/test_shell_import.py)。
- [宿主兼容](../tests/integration/test_platform_entry_compat.py)：切换 SDK 后使用新进程，避免前一个版本的导入缓存。没有 Plugin Pages 的旧版只运行入口和投递子集，不运行依赖 Dashboard 的完整套件。
- [投递与配置](../tests/unit/test_delivery_and_settings_compat.py)：检查未登录读取、敏感值回显、版本过期、保存失败、渲染时退订或换绑，以及适配器拒绝。页面模拟和 SDK 导入都不代表真实群已收到消息。
- [列表基准](design/group-page-performance.md)：检查不同关系密度下的建行、分页和读取次数。耗时受机器影响，不以固定毫秒数判定通过。

## 与上游 [#73](https://github.com/Maoer233/astrbot_plugin_steam_status_monitor/pull/73) 集成

当前分支可独立运行，不依赖未合并的渲染器。不要把测试用的混合目录作为安装包发布。若渲染改动同步进入目标分支：

1. 将图片主题、上下线图片的配置、`config_policy`、渲染器和配套工具一起接入。复用主题解析与通道策略；经典主题下关闭上下线图片不应丢失用户的图片偏好。未接入时保留现有图文逻辑。
2. 合并配置接口时保留 `configured_fields`、显式清空与旧掩码保留语义。QQ 的 `clear_secret` / `clear_callback` 和通用 `clear_fields` 共用校验。必须处理 SDK 保存返回 `False` 和抛异常两种情形；不要在保存前发布运行时状态。
3. 保留主群和分发群的接收范围、平台实例校验与临发送前复核。合并适配器时既要测试 OpenID 原样解析，也要检查实际 SDK 是否在最后一步拆分标识。
4. 有 `scripts/build_candidate.py` 后，在隔离检出中使用下方命令。适配脚本仅向原有白名单追加运行文件，构建与回读仍使用原构建器。`--check` 只查本分支补充清单，不代替构建。清单及输出目录应位于源码树外。

```sh
python scripts/compat_candidate.py snapshot --output ../tested-source.json
# 在同一份源码上通过回归后再构建
python scripts/compat_candidate.py build --tested-manifest ../tested-source.json --output-dir ../candidate
python scripts/compat_candidate.py verify --tested-manifest ../tested-source.json --output-dir ../candidate
```

发布前在隔离的测试机器人上核对：加群/退群或更换投递账号后不向旧会话发送；只关闭开始通知仍可结算；恢复预览取消不写入；重载后订阅、监控开关与通知偏好一致。不要使用生产群做批量通知测试。
