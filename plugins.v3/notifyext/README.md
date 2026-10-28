# NotifyExt（消息通知扩展）· MoviePilot V3 兼容版

原版：[wikrin/MoviePilot-Plugins](https://github.com/wikrin/MoviePilot-Plugins) 的 `NotifyExt` 2.3.1（V2 插件）。
本版本针对 MoviePilot **V3**（`_PluginBase` V3 契约）改写，用于在消息下发前按规则拦截或聚合通知。

## 与 V2 原版的差异

| 项目 | V2 原版 | 本版本 |
| --- | --- | --- |
| 配置界面 | Vue 联邦组件，规则存三张数据表 | Vuetify JSON 表单，规则存插件配置 |
| 延迟聚合 | 插件内 `BackgroundScheduler` | `app.sdk.scheduler.add_plugin_once_job`（宿主一次性任务） |
| 消息对象 | `app.schemas.message.Notification` | `app.schemas.message.Message` |
| 拦截方式 | `get_module()` 劫持 `post_message` | 相同；返回 `True` 即短路，不再下发 |

## 工作方式

`get_module()` 声明接管系统 `post_message`：

1. 消息进入 `handle_post_message`，依次匹配启用规则的「通知类型 / 内容类型 / 标题正则 / 正文正则」；
2. 未命中：返回 `None`，消息按原链路继续下发；
3. 命中且处理方式为 `block`，或聚合等待时间为 0：返回 `True`，该消息**不推送**（消息中心仍会记录，因为入库发生在下发之前）；
4. 命中且处理方式为 `aggregate` 且等待时间大于 0：消息暂存到分组，等待时间结束后合并成一条再发送，发送时带 `_passing` 标记避免二次拦截。

## 安装

本地插件源（推荐，便于持续修改）：

1. 把本目录所在仓库放入 `PLUGIN_LOCAL_REPO_PATHS`（例如 `/config/plugins/local-plugins`）；
2. 插件市场会显示 `NotifyExt 3.0.0`（本地来源），直接安装即可。

或直接解压 `releases/NotifyExt-3.0.0.zip` 到本地源根目录，再用插件市场安装。

## 已知限制

- 聚合状态保存在插件数据（`save_data("cache")`），但恢复时不自动重排任务；插件重载后未发出的聚合内容会在下次同组消息到来时一并发出。
- 不带 `userid` 的消息在宿主的 `plugin_short_circuit` 只对返回非空、非 list 生效；因此本插件返回 `True` 而不是 `False`。
- 只在插件启用状态下生效；禁用后立即恢复原始通知行为。
