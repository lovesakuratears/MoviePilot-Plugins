"""
消息通知扩展（MoviePilot V3 兼容版）。

拦截系统的 ``post_message`` 模块分发：命中规则的消息可以「直接丢弃」或
「延迟聚合后合并发送」，未命中的消息保持原样继续下发。

与原版（V2）的差异：
- 不再自建 ``BackgroundScheduler``，聚合延迟使用宿主
  ``app.sdk.scheduler.add_plugin_once_job``，插件重载或卸载时自动清理；
- 规则配置改为 Vuetify JSON 表单，规则集合保存在插件配置里，便于界面维护；
- 消息对象使用 V3 的 ``app.schemas.message.Message``。
"""

import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

from app.plugins import _PluginBase
from app.schemas.message import Message
from app.schemas.types import MessageType, NotificationType
from app.sdk.chain import ChainBase
from app.sdk.logging import logger
from app.sdk.scheduler import add_plugin_once_job, remove_plugin_once_job

# 单次匹配时参与正则匹配的消息字段
MATCH_FIELDS = ("title", "text")

# 内容类型枚举的名称到取值映射，用于表单下拉框
CONTENT_TYPES = {item.name: item.value for item in NotificationType}

# 规则动作说明
ACTION_BLOCK = "block"
ACTION_AGGREGATE = "aggregate"

# 插件日志保留条数（存插件数据，供详情页复查）
LOG_LIMIT = 200

# 详情页展示的日志条数
LOG_DISPLAY = 20

# 「季.集」标记，如 S01E14（容忍空格与小写）
SEASON_EP_RE = re.compile(r"S\s*(\d{1,2})\s*[Ee]\s*(\d{1,3})", re.IGNORECASE)

# 仅「季」标记，如 S02（前后不能紧邻字母数字，避免误伤 S01E14 的一部分）
SEASON_RE = re.compile(r"(?<![0-9A-Za-z])S\s*(\d{1,2})(?![0-9A-Za-z])", re.IGNORECASE)

# 年份标记，如 2026
YEAR_RE = re.compile(r"(?:19|20)\d{2}")

# 标题归一化用（实体提取兜底）
TITLE_NORM_RE = re.compile(r"[^0-9a-z\u4e00-\u9fff]+")

# 预设规则库：用户在配置页按需一键添加
PRESET_RULES: List[Dict[str, Any]] = [
    {
        "id": "download_failed",
        "name": "下载失败",
        "desc": "拦截标题包含「种子下载失败」的告警，命中后不推送（仍写入消息中心）。",
        "rule": {
            "name": "下载失败",
            "enabled": True,
            "mtype": MessageType.Manual.value,
            "ctype": "",
            "title_pattern": "种子下载失败",
            "text_pattern": "",
            "action": ACTION_BLOCK,
            "wait_minutes": 0,
            "entity_mode": False,
        },
    },
    {
        "id": "entity_download_merge",
        "name": "同集下载与入库合并",
        "desc": "同一影视同一集/季的「开始下载」与「已入库」消息合并为一条发送"
                "（按 年份+季集 判定同一实体），等待 30 分钟；匹配条件可按站点文案自行调整。",
        "rule": {
            "name": "同集下载与入库",
            "enabled": True,
            "mtype": "",
            "ctype": "",
            "title_pattern": "",
            "text_pattern": "已入库|种子[：:]",
            "action": ACTION_AGGREGATE,
            "wait_minutes": 30,
            "entity_mode": True,
        },
    },
]


class ApiResponse(BaseModel):
    """V3 API 统一响应模型"""

    success: bool = Field(..., description="是否成功")
    message: str = Field("", description="消息")
    data: Optional[Dict[str, Any]] = Field(None, description="数据")


class NotifyExt(_PluginBase):
    """按规则拦截或聚合消息通知。"""

    plugin_name = "消息通知扩展"
    plugin_desc = "按正则规则拦截消息，或在指定时间窗口内聚合同类消息后合并发送。"
    plugin_icon = "message_a.png"
    plugin_version = "3.0.0"
    plugin_label = "工具,消息通知"
    plugin_author = "Attente(原版) / local(V3 适配)"
    author_url = "https://github.com/wikrin"
    plugin_config_prefix = "notifyext_"
    plugin_order = 5
    auth_level = 1

    # 私有属性（仅类型注解；实例状态统一在 init_plugin 中初始化，避免可变类属性被实例共享）
    _enabled: bool
    _rules: List[Dict[str, Any]]
    _passing: bool
    _cache: Dict[str, List[Dict[str, Any]]]
    _has_config: bool

    def init_plugin(self, config: dict = None) -> None:
        """读取插件配置并恢复未发送的聚合消息。"""
        # 先取消上一轮遗留的聚合任务，避免重复调度
        previous_cache = getattr(self, "_cache", None) or {}
        for key in list(previous_cache.keys()):
            remove_plugin_once_job(
                self.__class__.__name__,
                f"{self.plugin_config_prefix}{key}",
            )
        # 实例级状态初始化
        self._enabled = False
        self._rules = []
        self._cache = {}
        self._passing = False
        self._has_config = config is not None
        if not config:
            return
        self._enabled = bool(config.get("enabled"))
        self._rules = self._normalize_rules(config.get("rules"))
        self._cache = self._restore_cache()

    def _restore_cache(self) -> Dict[str, List[Dict[str, Any]]]:
        """
        从插件数据读回未发送的聚合消息，并按剩余等待时间重排发送任务。

        :return: 恢复后的聚合缓存
        """
        saved = self.get_data(key="cache")
        if not isinstance(saved, dict):
            return {}
        restored: Dict[str, List[Dict[str, Any]]] = {}
        now = time.time()
        for key, messages in saved.items():
            if not isinstance(messages, list) or not messages:
                continue
            restored[key] = messages
            # 插件未启用时不重排任务，缓存保留，待启用后随新消息一并发送
            if not self._enabled:
                continue
            deadlines = [
                item.get("deadline") or 0
                for item in messages
                if isinstance(item, dict)
            ]
            deadline = max([d for d in deadlines if d], default=0)
            if deadline:
                delay_seconds = max(1, int(deadline - now))
            else:
                # 兼容没有 deadline 的旧缓存：按规则等待时间补排
                rule = self._rule_by_key(key) or {}
                delay_seconds = max(1, int(rule.get("wait_minutes") or 1) * 60)
            scheduled = add_plugin_once_job(
                plugin_id=self.__class__.__name__,
                job_id=f"{self.plugin_config_prefix}{key}",
                func=self._flush_group,
                name=f"{self.plugin_name} 聚合发送 {key}",
                delay_seconds=delay_seconds,
                func_kwargs={"key": key},
            )
            if scheduled:
                # 标记任务已注册，后续消息入组时无需重复注册
                if messages and isinstance(messages[0], dict):
                    messages[0]["scheduled"] = True
            else:
                logger.warning(f"通知扩展：恢复聚合任务失败，分组 {key} 将在下次同组消息到达时发送")
        if restored:
            self.save_data(key="cache", value=restored)
        return restored

    def get_state(self) -> bool:
        """返回插件启用状态。"""
        return bool(getattr(self, "_enabled", False))

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """本插件不注册远程命令。"""
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        """注册规则增删接口，供配置页按钮调用。"""
        return [
            {
                "path": "/add_rule",
                "endpoint": self._api_add_rule,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "新增规则",
                "description": "追加一条默认规则并保存插件配置",
                "response_model": ApiResponse,
            },
            {
                "path": "/delete_rule",
                "endpoint": self._api_delete_rule,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "删除规则",
                "description": "按索引删除一条规则并保存插件配置",
                "response_model": ApiResponse,
            },
            {
                "path": "/add_preset",
                "endpoint": self._api_add_preset,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "添加预设规则",
                "description": "按预设 id 追加一条预设规则并保存插件配置",
                "response_model": ApiResponse,
            },
            {
                "path": "/flush_group",
                "endpoint": self._api_flush_group,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "立即发送聚合分组",
                "description": "取消等待任务并立即合并发送指定分组",
                "response_model": ApiResponse,
            },
            {
                "path": "/clear_group",
                "endpoint": self._api_clear_group,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "清空聚合分组",
                "description": "丢弃指定分组中未发送的消息",
                "response_model": ApiResponse,
            },
        ]

    def _api_add_rule(self) -> Dict[str, Any]:
        """追加一条默认规则并持久化配置。"""
        rules = list(getattr(self, "_rules", None) or [])
        new_rule = self._default_rule()
        new_rule["name"] = f"新规则 {len(rules) + 1}"
        new_rule["id"] = uuid.uuid4().hex[:8]
        rules.append(new_rule)
        self._persist_rules(rules)
        self._log_event("规则新增", f"手动新增规则「{new_rule['name']}」，当前共 {len(rules)} 条")
        return {
            "success": True,
            "message": f"已新增规则，当前共 {len(rules)} 条",
            "data": {"count": len(rules)},
        }

    def _api_add_preset(self, preset_id: str = "") -> Dict[str, Any]:
        """按预设 id 追加一条预设规则并持久化配置。"""
        preset = next(
            (item for item in PRESET_RULES if item.get("id") == str(preset_id)), None
        )
        if not preset:
            return {
                "success": False,
                "message": f"预设 {preset_id} 不存在",
                "data": None,
            }
        rules = list(getattr(self, "_rules", None) or [])
        new_rule = dict(preset.get("rule") or {})
        new_rule["id"] = uuid.uuid4().hex[:8]
        rules.append(new_rule)
        self._persist_rules(rules)
        self._log_event(
            "规则新增",
            f"添加预设「{preset.get('name')}」，当前共 {len(rules)} 条",
        )
        return {
            "success": True,
            "message": f"已添加预设「{preset.get('name')}」，当前共 {len(rules)} 条",
            "data": {"count": len(rules)},
        }

    def _api_flush_group(self, key: str = "") -> Dict[str, Any]:
        """取消等待任务并立即合并发送指定分组。"""
        key = str(key or "")
        cache = getattr(self, "_cache", None) or {}
        if key not in cache:
            return {"success": False, "message": f"分组 {key} 不存在", "data": None}
        remove_plugin_once_job(self.__class__.__name__, f"{self.plugin_config_prefix}{key}")
        self._flush_group(key)
        return {"success": True, "message": "已立即发送该分组", "data": None}

    def _api_clear_group(self, key: str = "") -> Dict[str, Any]:
        """丢弃指定分组中未发送的消息。"""
        key = str(key or "")
        cache = getattr(self, "_cache", None) or {}
        if key not in cache:
            return {"success": False, "message": f"分组 {key} 不存在", "data": None}
        remove_plugin_once_job(self.__class__.__name__, f"{self.plugin_config_prefix}{key}")
        dropped = len(cache.pop(key) or [])
        self.save_data(key="cache", value=self._cache)
        self._log_event("分组清空", f"分组 {key} 已丢弃 {dropped} 条未发送消息")
        return {
            "success": True,
            "message": f"已丢弃 {dropped} 条未发送消息",
            "data": {"dropped": dropped},
        }

    def _api_delete_rule(self, index: int = -1) -> Dict[str, Any]:
        """按索引删除规则并持久化配置。"""
        rules = list(getattr(self, "_rules", None) or [])
        try:
            position = int(index)
        except (TypeError, ValueError):
            position = -1
        if not 0 <= position < len(rules):
            return {
                "success": False,
                "message": f"规则索引 {index} 不存在",
                "data": {"count": len(rules)},
            }
        removed = rules.pop(position)
        self._persist_rules(rules)
        self._log_event(
            "规则删除",
            f"已删除规则「{removed.get('name')}」，剩余 {len(rules)} 条",
        )
        return {
            "success": True,
            "message": f"已删除规则「{removed.get('name')}」",
            "data": {"count": len(rules)},
        }

    def _persist_rules(self, rules: List[Dict[str, Any]]) -> None:
        """把规则列表写回插件配置并立即生效。"""
        self._rules = rules
        self.update_config(
            {
                "enabled": bool(getattr(self, "_enabled", False)),
                "rules": rules,
            }
        )

    def get_form(self) -> Tuple[Optional[List[dict]], Dict[str, Any]]:
        """返回插件配置表单与默认配置，按现有规则逐条生成编辑区块。"""
        msgtype_options = [
            {"title": item.value, "value": item.value} for item in MessageType
        ]
        action_options = [
            {"title": "直接拦截（不发送）", "value": ACTION_BLOCK},
            {"title": "聚合后发送", "value": ACTION_AGGREGATE},
        ]
        enabled = bool(getattr(self, "_enabled", False))
        rules = list(getattr(self, "_rules", None) or [])
        if not rules and not getattr(self, "_has_config", False):
            # 首次安装：提供一条示例规则，保存后即可生效
            rules = [self._default_rule()]
        content: List[dict] = [
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "class": "mb-3",
                    "text": "命中规则的消息会在发送前被处理：选择「直接拦截」时不推送但仍写入消息中心；"
                            "选择「聚合后发送」时先暂存，等待时间结束后把同一规则的消息合并成一条发送。"
                            "可从下方预设一键添加常用规则；拦截与聚合过程记录在插件详情页的「插件日志」中，便于事后复查。",
                },
            },
            {
                "component": "VRow",
                "content": [
                    {
                        "component": "VCol",
                        "props": {"cols": 12, "md": 4},
                        "content": [
                            {
                                "component": "VSwitch",
                                "props": {
                                    "model": "enabled",
                                    "label": "启用插件",
                                    "color": "primary",
                                },
                            }
                        ],
                    },
                    {
                        "component": "VCol",
                        "props": {"cols": 12, "md": 4},
                        "content": [
                            {
                                "component": "VBtn",
                                "props": {
                                    "color": "primary",
                                    "variant": "flat",
                                    "prependIcon": "mdi-plus",
                                },
                                "events": {
                                    "click": {
                                        "api": "plugin/NotifyExt/add_rule",
                                        "method": "post",
                                        "params": {},
                                    }
                                },
                                "text": "新增规则",
                            }
                        ],
                    },
                ],
            },
        ]
        # 预设规则区：用户按需一键添加，添加后可在下方卡片中继续调整
        preset_cards = [
            {
                "component": "VCard",
                "props": {"variant": "outlined", "class": "mb-2"},
                "content": [
                    {
                        "component": "VCardTitle",
                        "props": {"class": "py-2 text-subtitle-1"},
                        "text": preset.get("name") or "",
                    },
                    {
                        "component": "VCardText",
                        "props": {"class": "pt-0"},
                        "content": [
                            {
                                "component": "div",
                                "props": {"class": "text-body-2 mb-2"},
                                "text": preset.get("desc") or "",
                            },
                            {
                                "component": "div",
                                "props": {"class": "text-right"},
                                "content": [
                                    {
                                        "component": "VBtn",
                                        "props": {
                                            "color": "primary",
                                            "variant": "tonal",
                                            "size": "small",
                                            "prependIcon": "mdi-bookmark-plus-outline",
                                        },
                                        "events": {
                                            "click": {
                                                "api": "plugin/NotifyExt/add_preset",
                                                "method": "post",
                                                "params": {"preset_id": preset.get("id")},
                                            }
                                        },
                                        "text": "添加此规则",
                                    }
                                ],
                            },
                        ],
                    },
                ],
            }
            for preset in PRESET_RULES
        ]
        content.append(
            {
                "component": "VCard",
                "props": {"variant": "tonal", "class": "mb-3"},
                "content": [
                    {
                        "component": "VCardTitle",
                        "props": {"class": "py-2 text-subtitle-1"},
                        "text": "预设规则（按需添加，添加后可在下方卡片中调整）",
                    },
                    {"component": "VCardText", "content": preset_cards},
                ],
            }
        )
        if not rules:
            content.append(
                {
                    "component": "VAlert",
                    "props": {"type": "warning", "variant": "tonal", "class": "mb-3"},
                    "text": "当前没有任何规则：点击上方「新增规则」创建，然后重新打开本配置页进行编辑。",
                }
            )
        for index, rule in enumerate(rules):
            content.append(
                self._rule_card(index, rule, msgtype_options, action_options)
            )
        content.append(
            {
                "component": "VAlert",
                "props": {"type": "warning", "variant": "tonal", "class": "mt-3"},
                "text": "「新增规则 / 删除规则」会立即写入插件配置；"
                        "操作后请关闭并重新打开配置页再继续编辑，避免用旧页面保存覆盖改动。",
            }
        )
        form = [{"component": "VForm", "content": content}]
        model = {
            "enabled": enabled,
            "rules": rules,
        }
        return form, model

    @staticmethod
    def _rule_card(
        index: int,
        rule: Dict[str, Any],
        msgtype_options: List[dict],
        action_options: List[dict],
    ) -> dict:
        """
        生成单条规则的编辑区块，字段绑定 ``rules.<index>.*``。

        :param index: 规则在配置列表中的下标
        :param rule: 规则配置（用于展示标题）
        :param msgtype_options: 通知类型下拉项
        :param action_options: 处理方式下拉项
        :return: Vuetify JSON 卡片
        """

        def field(col_md: int, component: str, model: str, label: str,
                  **extra: Any) -> dict:
            props = {"model": model, "label": label}
            props.update(extra)
            return {
                "component": "VCol",
                "props": {"cols": 12, "md": col_md},
                "content": [{"component": component, "props": props}],
            }

        prefix = f"rules.{index}"
        # 配置期正则防呆：写错的正则直接标红提示，而不是等到运行时才告警
        pattern_errors: List[str] = []
        for err_label, err_pattern in (
            ("标题正则", rule.get("title_pattern")),
            ("正文正则", rule.get("text_pattern")),
        ):
            if not err_pattern:
                continue
            try:
                re.compile(err_pattern)
            except re.error as exc:
                pattern_errors.append(f"{err_label}「{err_pattern}」无效：{exc}")
        error_alerts: List[dict] = [
            {
                "component": "VAlert",
                "props": {
                    "type": "error",
                    "variant": "tonal",
                    "density": "compact",
                    "class": "mb-2",
                    "text": err_text,
                },
            }
            for err_text in pattern_errors
        ]
        rows: List[dict] = [
            {
                "component": "VRow",
                "content": [
                    field(6, "VTextField", f"{prefix}.name",
                          "规则名称（用于区分聚合分组）",
                          placeholder="例如：下载失败"),
                    field(6, "VSwitch", f"{prefix}.enabled",
                          "启用该规则", color="primary"),
                ],
            },
            {
                "component": "VRow",
                "content": [
                    field(6, "VSelect", f"{prefix}.mtype",
                          "通知类型（留空表示全部）",
                          items=msgtype_options,
                          item_title="title", item_value="value",
                          clearable=True),
                    field(6, "VSelect", f"{prefix}.ctype",
                          "内容类型（留空表示全部）",
                          items=[
                              {"title": item.value, "value": item.name}
                              for item in NotificationType
                          ],
                          item_title="title", item_value="value",
                          clearable=True),
                ],
            },
            {
                "component": "VRow",
                "content": [
                    field(6, "VTextField", f"{prefix}.title_pattern",
                          "标题正则（留空表示不限制）",
                          placeholder="例如：种子下载失败"),
                    field(6, "VTextField", f"{prefix}.text_pattern",
                          "正文正则（留空表示不限制）",
                          placeholder="例如：无法打开链接"),
                ],
            },
            {
                "component": "VRow",
                "content": [
                    field(4, "VSelect", f"{prefix}.action",
                          "处理方式",
                          items=action_options,
                          item_title="title", item_value="value"),
                    field(4, "VTextField", f"{prefix}.wait_minutes",
                          "聚合等待时间（分钟）",
                          type="number",
                          hint="仅聚合方式使用，0 表示按拦截处理；"
                               "非数字按 0（拦截）处理",
                          persistent_hint=True),
                    field(4, "VSwitch", f"{prefix}.entity_mode",
                          "同影视同集/季才合并",
                          color="primary",
                          hint="实体聚合：按「年份+季集」判定同一影视，"
                               "避免不同剧同集被误合",
                          persistent_hint=True),
                ],
            },
        ]
        return {
            "component": "VCard",
            "props": {"variant": "outlined", "class": "mb-3"},
            "content": [
                {
                    "component": "VCardTitle",
                    "props": {"class": "py-2"},
                    "text": f"规则 {index + 1}：{rule.get('name') or '未命名规则'}",
                },
                {
                    "component": "VCardText",
                    "content": error_alerts + rows,
                },
                {
                    "component": "div",
                    "props": {"class": "text-right pb-3 pr-4"},
                    "content": [
                        {
                            "component": "VBtn",
                            "props": {
                                "color": "error",
                                "variant": "text",
                                "size": "small",
                                "prependIcon": "mdi-delete-outline",
                            },
                            "events": {
                                "click": {
                                    "api": "plugin/NotifyExt/delete_rule",
                                    "method": "post",
                                    "params": {"index": index},
                                }
                            },
                            "text": "删除该规则",
                        }
                    ],
                },
            ],
        }

    def get_page(self) -> Optional[List[dict]]:
        """返回插件详情页：规则与命中统计、聚合缓存预览、插件日志。"""
        rules = getattr(self, "_rules", None) or []
        cache = getattr(self, "_cache", None) or {}
        if not getattr(self, "_enabled", False):
            return [
                {
                    "component": "VAlert",
                    "props": {"type": "warning", "text": "插件未启用"},
                }
            ]
        stats = self._load_stats()
        logs = self._load_logs()
        pages: List[dict] = [
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "class": "mb-3",
                    "text": f"已启用 {sum(1 for rule in rules if rule.get('enabled'))} 条规则，"
                            f"当前聚合缓存 {len(cache)} 组，插件日志 {len(logs)} 条。",
                },
            }
        ]

        # ---- 规则与命中统计 ----
        if rules:
            rule_rows: List[dict] = []
            for rule in rules:
                hits = stats.get(str(rule.get("id") or rule.get("name")), 0)
                action_text = "聚合后发送" if rule.get("action") == ACTION_AGGREGATE else "直接拦截"
                suffix = f"；{action_text} · 等待 {rule.get('wait_minutes')} 分钟"
                if rule.get("entity_mode"):
                    suffix += " · 实体聚合（同影视同集/季）"
                rule_rows.append(
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VChip",
                                        "props": {
                                            "color": "primary" if rule.get("enabled") else "grey",
                                            "label": True,
                                            "class": "mr-2",
                                        },
                                        "text": rule.get("name") or "未命名规则",
                                    },
                                    {
                                        "component": "VChip",
                                        "props": {
                                            "color": "amber",
                                            "label": True,
                                            "class": "mr-2",
                                        },
                                        "text": f"命中 {hits} 次",
                                    },
                                    {
                                        "component": "span",
                                        "text": " 正则："
                                                f"{rule.get('title_pattern') or '-'} / "
                                                f"{rule.get('text_pattern') or '-'}"
                                                f"{suffix}",
                                    },
                                ],
                            }
                        ],
                    }
                )
            pages.append(
                {
                    "component": "VCard",
                    "props": {"variant": "outlined", "class": "mb-3"},
                    "content": [
                        {
                            "component": "VCardTitle",
                            "props": {"class": "py-2 text-subtitle-1"},
                            "text": "规则与命中统计",
                        }
                    ] + rule_rows,
                }
            )

        # ---- 聚合缓存预览与操作 ----
        group_cards: List[dict] = []
        now = time.time()
        for key, messages in (cache or {}).items():
            if not isinstance(messages, list) or not messages:
                continue
            rule = self._rule_by_key(key) or {}
            base, _, entity = key.partition("@")
            label = str(rule.get("name") or base)
            display = f"{label} / {entity}" if entity else label
            deadlines = [
                item.get("deadline") or 0
                for item in messages
                if isinstance(item, dict)
            ]
            deadline = max([d for d in deadlines if d], default=0)
            if deadline > now:
                remain_text = f"剩余约 {max(1, int((deadline - now) / 60) + 1)} 分钟"
            else:
                remain_text = "待发送"
            preview: List[dict] = []
            for item in messages:
                if not isinstance(item, dict):
                    continue
                text = " ".join((item.get("text") or "").split())[:80]
                line = f"{item.get('time')}｜{item.get('title') or '-'}"
                if text:
                    line += f"｜{text}"
                preview.append(
                    {
                        "component": "div",
                        "props": {"class": "text-body-2 py-1"},
                        "text": line,
                    }
                )
            group_cards.append(
                {
                    "component": "VCard",
                    "props": {"variant": "outlined", "class": "mb-2"},
                    "content": [
                        {
                            "component": "VCardTitle",
                            "props": {"class": "py-2 text-subtitle-1"},
                            "text": f"{display}（{len(messages)} 条，{remain_text}）",
                        },
                        {
                            "component": "VCardText",
                            "props": {"class": "pt-0"},
                            "content": preview,
                        },
                        {
                            "component": "div",
                            "props": {"class": "text-right pb-3 pr-4"},
                            "content": [
                                {
                                    "component": "VBtn",
                                    "props": {
                                        "color": "primary",
                                        "variant": "text",
                                        "size": "small",
                                        "prependIcon": "mdi-send-outline",
                                    },
                                    "events": {
                                        "click": {
                                            "api": "plugin/NotifyExt/flush_group",
                                            "method": "post",
                                            "params": {"key": key},
                                        }
                                    },
                                    "text": "立即发送",
                                },
                                {
                                    "component": "VBtn",
                                    "props": {
                                        "color": "error",
                                        "variant": "text",
                                        "size": "small",
                                        "class": "ml-2",
                                        "prependIcon": "mdi-delete-outline",
                                    },
                                    "events": {
                                        "click": {
                                            "api": "plugin/NotifyExt/clear_group",
                                            "method": "post",
                                            "params": {"key": key},
                                        }
                                    },
                                    "text": "清空",
                                },
                            ],
                        },
                    ],
                }
            )
        pages.append(
            {
                "component": "VCard",
                "props": {"variant": "tonal", "class": "mb-3"},
                "content": [
                    {
                        "component": "VCardTitle",
                        "props": {"class": "py-2 text-subtitle-1"},
                        "text": f"聚合缓存（{len(group_cards)} 组等待发送）",
                    },
                    {
                        "component": "VCardText",
                        "content": group_cards
                        or [
                            {
                                "component": "div",
                                "props": {"class": "text-body-2 text-medium-emphasis"},
                                "text": "暂无等待发送的聚合消息。",
                            }
                        ],
                    },
                ],
            }
        )

        # ---- 插件日志（存插件数据，供事后复查）----
        shown_logs = logs[:LOG_DISPLAY]
        log_rows: List[dict] = [
            {
                "component": "div",
                "props": {"class": "text-body-2 py-1"},
                "text": f"{item.get('time')}｜[{item.get('event')}] {item.get('detail')}",
            }
            for item in shown_logs
        ] or [
            {
                "component": "div",
                "props": {"class": "text-body-2 text-medium-emphasis"},
                "text": "暂无日志：拦截、聚合入组、合并发送等事件会记录在这里。",
            }
        ]
        pages.append(
            {
                "component": "VCard",
                "props": {"variant": "outlined"},
                "content": [
                    {
                        "component": "VCardTitle",
                        "props": {"class": "py-2 text-subtitle-1"},
                        "text": f"插件日志（显示最近 {len(shown_logs)} 条，共 {len(logs)} 条，最多保留 {LOG_LIMIT} 条）",
                    },
                    {"component": "VCardText", "props": {"class": "pt-0"}, "content": log_rows},
                ],
            }
        )
        return pages

    def get_module(self) -> Dict[str, Any]:
        """声明接管系统 post_message 模块。"""
        return {"post_message": self.handle_post_message}

    def handle_post_message(self, message: Message = None, *args: Any, **kwargs: Any) -> Any:
        """
        接管消息下发：命中规则时拦截或聚合，未命中时返回 None 放行。

        :param message: 待下发的消息对象
        :return: 拦截或已聚合时返回 True，放行时返回 None
        """
        if not getattr(self, "_enabled", False) or message is None:
            return None
        # 插件自身重新下发合并消息时不再二次处理，避免递归
        if getattr(self, "_passing", False):
            return None
        try:
            return self._process_message(message)
        except Exception as err:
            logger.error(f"通知扩展处理消息出错：{err}")
            return None

    def _process_message(self, message: Message) -> Optional[bool]:
        """
        按规则处理单条消息。

        :param message: 待处理消息
        :return: 已拦截或已入组时返回 True，否则返回 None
        """
        for rule in getattr(self, "_rules", None) or []:
            if not rule.get("enabled") or not self._rule_matches(rule, message):
                continue
            action = rule.get("action") or ACTION_BLOCK
            self._bump_hits(rule)
            if action == ACTION_AGGREGATE and self._aggregate_enabled(rule):
                # _enqueue 内部会记录插件日志
                self._enqueue(rule, message)
                return True
            self._log_event(
                "拦截",
                f"规则「{rule.get('name')}」｜{self._message_summary(message)}",
            )
            return True
        return None

    def _load_logs(self) -> List[Dict[str, Any]]:
        """读取插件日志（非服务日志，存插件数据供详情页复查）。"""
        logs = self.get_data(key="logs")
        if not isinstance(logs, list):
            return []
        return [item for item in logs if isinstance(item, dict)]

    def _log_event(self, event: str, detail: str) -> None:
        """
        记录一条插件日志：写入插件数据（详情页展示）并同步到服务日志。

        :param event: 事件类型，如「拦截」「聚合入组」「合并发送」
        :param detail: 事件详情（含消息摘要）
        """
        logs = self._load_logs()
        logs.insert(
            0,
            {
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "event": event,
                "detail": detail,
            },
        )
        del logs[LOG_LIMIT:]
        try:
            self.save_data(key="logs", value=logs)
        except Exception as err:
            logger.warning(f"通知扩展：写入插件日志失败：{err}")
        logger.info(f"通知扩展：[{event}] {detail}")

    def _load_stats(self) -> Dict[str, int]:
        """读取规则命中统计。"""
        stats = self.get_data(key="stats")
        if not isinstance(stats, dict):
            return {}
        return {str(k): int(v or 0) for k, v in stats.items() if isinstance(v, (int, float))}

    def _bump_hits(self, rule: Dict[str, Any]) -> None:
        """
        累加规则命中次数（拦截或入组各计一次），存插件数据而非配置，
        避免高频更新配置触发插件重载。

        :param rule: 命中的规则
        """
        rule_id = str(rule.get("id") or rule.get("name") or "")
        if not rule_id:
            return
        stats = self._load_stats()
        stats[rule_id] = stats.get(rule_id, 0) + 1
        try:
            self.save_data(key="stats", value=stats)
        except Exception as err:
            logger.warning(f"通知扩展：写入命中统计失败：{err}")

    @staticmethod
    def _message_summary(message: Message, text_limit: int = 120) -> str:
        """
        生成单行消息摘要，供日志事后复查。

        :param message: 消息对象
        :param text_limit: 正文截断长度
        :return: 形如「类型 Manual/DownloadFail｜标题 …｜正文 …」的摘要
        """
        mtype = (message.mtype.value if message.mtype else "") or "-"
        ctype = (message.ctype.name if message.ctype else "") or "-"
        text = " ".join((message.text or "").split())
        if len(text) > text_limit:
            text = text[:text_limit] + "…"
        return f"类型 {mtype}/{ctype}｜标题 {message.title or '-'}｜正文 {text or '-'}"

    @staticmethod
    def _rule_matches(rule: Dict[str, Any], message: Message) -> bool:
        """
        判断消息是否命中规则。

        :param rule: 规则配置
        :param message: 待判断消息
        :return: 全部条件满足时返回 True
        """
        mtype = (message.mtype.value if message.mtype else "") or ""
        if rule.get("mtype") and rule.get("mtype") != mtype:
            return False
        ctype = (message.ctype.name if message.ctype else "") or ""
        if rule.get("ctype") and rule.get("ctype") != ctype:
            return False
        if not NotifyExt._match_pattern(rule.get("title_pattern"), message.title):
            return False
        if not NotifyExt._match_pattern(rule.get("text_pattern"), message.text):
            return False
        return True

    @staticmethod
    def _match_pattern(pattern: Optional[str], value: Optional[str]) -> bool:
        """
        按正则匹配单个字段，未配置正则时视为通过；非法正则不会命中，避免拦截正常消息。

        :param pattern: 正则表达式
        :param value: 待匹配文本
        :return: 命中或未配置时返回 True
        """
        if not pattern:
            return True
        try:
            return bool(re.search(pattern, value or ""))
        except re.error as err:
            logger.warning(f"通知扩展：正则 {pattern} 无效，已跳过该条件：{err}")
            return False

    @staticmethod
    def _aggregate_enabled(rule: Dict[str, Any]) -> bool:
        """判断规则是否启用真正的聚合等待（等待时间为 0 时按拦截处理）。"""
        return int(rule.get("wait_minutes") or 0) > 0

    def _rule_key(self, rule: Dict[str, Any], message: Optional[Message] = None) -> str:
        """
        返回规则的聚合分组键。

        普通规则按规则唯一 id 分组（避免重名规则互相串组）；
        开启实体聚合的规则再追加「年份+季集」实体键，保证只有
        同一影视同一集/季的消息才会合并。

        :param rule: 命中的规则
        :param message: 待聚合消息（实体模式下用于提取实体键）
        :return: 形如 ``<规则id>`` 或 ``<规则id>@<实体键>`` 的分组键
        """
        rule_id = str(rule.get("id") or rule.get("name") or "default")
        if rule.get("entity_mode") and message is not None:
            return f"{rule_id}@{self._entity_key(message)}"
        return rule_id

    @classmethod
    def _entity_key(cls, message: Message) -> str:
        """
        从消息中提取影视实体键（年份 + 季/集）。

        判定顺序：SxxExx（精确到集）→ 仅 Sxx（整季）→ 标题归一化兜底
        （兜底时只有标题一致的消息才会合并，宁可少合不错合）。

        :param message: 待提取的消息
        :return: 形如 ``2026-S01E14``、``S02`` 或 ``T<归一化标题>`` 的实体键
        """
        text = f"{message.title or ''} {message.text or ''}"
        match = SEASON_EP_RE.search(text)
        if match:
            entity = f"S{int(match.group(1)):02d}E{int(match.group(2)):02d}"
        else:
            season_only = SEASON_RE.search(text)
            if not season_only:
                normalized = TITLE_NORM_RE.sub("", (message.title or "").lower())
                return f"T{normalized[:40]}" if normalized else "T-"
            entity = f"S{int(season_only.group(1)):02d}"
        year = YEAR_RE.search(text)
        if year:
            entity = f"{year.group(0)}-{entity}"
        return entity

    def _enqueue(self, rule: Dict[str, Any], message: Message) -> None:
        """
        把消息加入聚合分组，并排定该组的发送任务。

        时间窗口以组内首条消息为准固定下来：组非空时不重复注册任务，
        避免消息持续到达时任务被反复重排导致窗口无限后推。

        :param rule: 命中的规则
        :param message: 待聚合消息
        """
        key = self._rule_key(rule, message)
        wait = int(rule.get("wait_minutes") or 0)
        snapshot = message.model_copy(deep=True).model_dump(mode="python")
        group = self._cache.setdefault(key, [])
        # 首条消息、或上一次注册失败（条目未标记 scheduled）时才需要注册任务
        needs_register = not group or not group[0].get("scheduled")
        now = time.time()
        if group:
            # 沿用首条消息的截止时间，窗口不随后续消息后推
            deadline = group[0].get("deadline") or (now + wait * 60)
        else:
            deadline = now + wait * 60
        group.append(
            {
                "title": message.title,
                "text": message.text,
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                # 记录该组的发送截止时间，供插件重启后按剩余等待时间恢复任务
                "deadline": deadline,
                "payload": snapshot,
            }
        )
        self.save_data(key="cache", value=self._cache)
        remaining = max(1, int((deadline - now) / 60) + 1)
        rule_name = rule.get("name") or "未命名规则"
        _, _, entity = key.partition("@")
        group_label = f"{rule_name} / {entity}" if entity else rule_name
        self._log_event(
            "聚合入组",
            f"规则「{rule_name}」分组「{group_label}」｜{self._message_summary(message)}"
            f"｜组内 {len(group)} 条，约 {remaining} 分钟后合并发送",
        )
        if not needs_register:
            # 发送任务早已注册，无需重复注册
            return
        scheduled = add_plugin_once_job(
            plugin_id=self.__class__.__name__,
            job_id=f"{self.plugin_config_prefix}{key}",
            func=self._flush_group,
            name=f"{self.plugin_name} 聚合发送 {key}",
            delay_seconds=wait * 60,
            func_kwargs={"key": key},
        )
        if scheduled:
            group[0]["scheduled"] = True
            self.save_data(key="cache", value=self._cache)
        else:
            logger.warning(f"通知扩展：聚合任务注册失败，将立即发送分组 {key}")
            self._flush_group(key)

    def _flush_group(self, key: str) -> None:
        """
        发送并清空一个聚合分组。

        :param key: 聚合分组键
        """
        messages = self._cache.pop(key, [])
        if not messages:
            return
        self.save_data(key="cache", value=self._cache)
        rule = self._rule_by_key(key) or {}
        wait = int(rule.get("wait_minutes") or 0)
        # 分组键形如 <规则id>@<实体键>，合并标题显示规则名与实体
        base, _, entity = key.partition("@")
        label = str(rule.get("name") or base)
        window = f"{messages[0].get('time')} ~ {messages[-1].get('time')}（{wait} 分钟）"
        if entity:
            merged_title = f"{label} {entity} 共 {len(messages)} 条通知"
        else:
            merged_title = f"{label} 共 {len(messages)} 条通知"
        lines = ["聚合通知：", f"时间窗口：{window}", ""]
        for index, item in enumerate(messages, 1):
            lines.append(f"{index}. {item.get('title') or ''}")
            text = (item.get("text") or "").replace("\n", " / ")
            if text:
                lines.append(f"   {text}")
        merged_text = "\n".join(lines)
        payload = dict(messages[-1].get("payload") or {})
        payload["title"] = merged_title
        payload["text"] = merged_text
        payload["image"] = None
        payload["source"] = f"notifyext:{key}"
        try:
            self._passing = True
            ChainBase().post_message(Message(**payload))
            self._log_event(
                "合并发送",
                f"分组「{merged_title}」｜时间窗口 {window}",
            )
        except Exception as err:
            logger.error(f"通知扩展：聚合消息发送失败：{err}")
            self._log_event("发送失败", f"分组「{merged_title}」｜{err}")
        finally:
            self._passing = False

    def _rule_by_key(self, key: str) -> Optional[Dict[str, Any]]:
        """按分组键查找规则（兼容旧版本以规则名作为键的缓存）。"""
        base, _, _ = key.partition("@")
        for rule in getattr(self, "_rules", None) or []:
            rule_id = str(rule.get("id") or rule.get("name") or "")
            if rule_id == base or rule.get("name") == key:
                return rule
        return None

    @staticmethod
    def _default_rule() -> Dict[str, Any]:
        """返回表单默认规则。"""
        return {
            "id": uuid.uuid4().hex[:8],
            "name": "下载失败",
            "enabled": False,
            "mtype": MessageType.Manual.value,
            "ctype": "",
            "title_pattern": "种子下载失败",
            "text_pattern": "",
            "action": ACTION_BLOCK,
            "wait_minutes": 0,
            "entity_mode": False,
        }

    @staticmethod
    def _normalize_rules(value: Any) -> List[Dict[str, Any]]:
        """
        把界面提交的规则配置规整为规则列表，兼容单条对象和列表。

        :param value: 界面提交的规则配置
        :return: 规整后的规则列表
        """
        items: List[Any] = []
        if isinstance(value, dict):
            items = [value]
        elif isinstance(value, list):
            items = value
        rules: List[Dict[str, Any]] = []
        seen_ids = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                wait_minutes = int(item.get("wait_minutes") or 0)
            except (TypeError, ValueError):
                wait_minutes = 0
            # 每条规则保证唯一 id（聚合分组键），旧配置缺 id 时补生成
            rule_id = str(item.get("id") or "").strip() or uuid.uuid4().hex[:8]
            if rule_id in seen_ids:
                rule_id = uuid.uuid4().hex[:8]
            seen_ids.add(rule_id)
            rules.append(
                {
                    "id": rule_id,
                    "name": str(item.get("name") or "未命名规则").strip(),
                    "enabled": bool(item.get("enabled")),
                    "mtype": str(item.get("mtype") or "").strip(),
                    "ctype": str(item.get("ctype") or "").strip(),
                    "title_pattern": str(item.get("title_pattern") or "").strip(),
                    "text_pattern": str(item.get("text_pattern") or "").strip(),
                    "action": ACTION_AGGREGATE if item.get("action") == ACTION_AGGREGATE else ACTION_BLOCK,
                    "wait_minutes": max(0, wait_minutes),
                    "entity_mode": bool(item.get("entity_mode")),
                }
            )
        return rules

    def stop_service(self) -> None:
        """停止服务：清理聚合任务，聚合缓存保留以便恢复。"""
        for key in list((getattr(self, "_cache", None) or {}).keys()):
            remove_plugin_once_job(
                self.__class__.__name__,
                f"{self.plugin_config_prefix}{key}",
            )
