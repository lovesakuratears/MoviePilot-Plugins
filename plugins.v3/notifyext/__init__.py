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

# 下载消息正文里的片名来源（「描述：尚公主 | 第14集 | …」），优先级高于种子名
DESC_TITLE_RE = re.compile(r"描述[：:]\s*([^|\n]+)")

# 种子行片名前缀（「种子：Tigers Sniff the Rose 2026 S01E14 …」→ 取到季集标记之前）
SEED_RE = re.compile(r"种子[：:]\s*(.+?)\s+S\s*\d{1,2}\s*[Ee]", re.IGNORECASE)

# 中文集号（「第14集」），种子行缺 SxxExx 时的集号兜底
CN_EP_RE = re.compile(r"第\s*(\d{1,3})\s*集")

# 入库齐后仍未完成下载的兜底告警时长（小时，自组内首条下载起算）
TIMEOUT_HOURS = 6

# 6 小时兜底任务的 job_id 后缀（宿主同 id 重复注册语义未知，主任务与兜底任务分开）
TO_JOB_SUFFIX = "#to"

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
        "desc": "同一影视（年份+季+片名，下载侧片名取「描述：」字段、缺则用「种子：」行）的"
                "「开始下载」与「已入库」按状态机聚合：下载/入库集号凑齐立即合并发送；"
                "静默 5 分钟内有 2 条以上下载先推下载聚合；仅 1 条下载继续等待入库；"
                "首条下载起 6 小时未入库则推「下载异常」告警；匹配条件可按站点文案自行调整。",
        "rule": {
            "name": "同集下载与入库",
            "enabled": True,
            "mtype": "",
            "ctype": "",
            "title_pattern": "",
            "text_pattern": "已入库|种子[：:]",
            "action": ACTION_AGGREGATE,
            "wait_minutes": 5,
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
    plugin_version = "3.1.0"
    plugin_label = "工具,消息通知"
    plugin_author = "Attente(原版) / lovesakuratears(改)"
    author_url = "https://github.com/lovesakuratears"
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
        # 先取消上一轮遗留的聚合任务（含 6 小时兜底），避免重复调度
        for key in list((getattr(self, "_cache", None) or {}).keys()):
            self._remove_jobs(key)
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
        从插件数据读回未发送的聚合消息，并按规则重排发送任务。

        - 旧缓存条目回填状态机字段（``kind``/``ts``/``pushed``/``eps``）；
        - 普通规则按剩余静默时间重排单一任务；
        - 实体规则经 ``_schedule_entity_jobs`` 恢复「静默 + 6 小时兜底」双任务。

        :return: 恢复后的聚合缓存
        """
        saved = self.get_data(key="cache")
        if not isinstance(saved, dict):
            return {}
        restored: Dict[str, List[Dict[str, Any]]] = {}
        for key, messages in saved.items():
            if not isinstance(messages, list) or not messages:
                continue
            entries = [item for item in messages if isinstance(item, dict)]
            if not entries:
                continue
            for entry in entries:
                self._normalize_entry(entry)
            restored[key] = entries
        # 先挂到实例属性：_schedule_entity_jobs 内部经 self._cache 读写分组
        self._cache = restored
        if not restored:
            return restored
        if not self._enabled:
            # 插件未启用时不重排任务，缓存保留，待启用后随新消息一并发送
            self.save_data(key="cache", value=restored)
            return restored
        now = time.time()
        for key, entries in list(restored.items()):
            rule = self._rule_by_key(key) or {}
            if rule.get("entity_mode"):
                self._schedule_entity_jobs(key, int(rule.get("wait_minutes") or 0))
                continue
            deadlines = [item.get("deadline") or 0 for item in entries]
            deadline = max([d for d in deadlines if d], default=0)
            if deadline:
                delay_seconds = max(1, int(deadline - now))
            else:
                # 兼容没有 deadline 的旧缓存：按规则等待时间补排
                delay_seconds = max(1, int(rule.get("wait_minutes") or 1) * 60)
            scheduled = add_plugin_once_job(
                plugin_id=self.__class__.__name__,
                job_id=self._job_id(key),
                func=self._flush_group,
                name=f"{self.plugin_name} 聚合发送 {key}",
                delay_seconds=delay_seconds,
                func_kwargs={"key": key},
            )
            if scheduled:
                # 标记任务已注册，后续消息入组时无需重复注册
                entries[0]["scheduled"] = True
            else:
                logger.warning(f"通知扩展：恢复聚合任务失败，分组 {key} 将在下次同组消息到达时发送")
        self.save_data(key="cache", value=restored)
        return restored

    @classmethod
    def _normalize_entry(cls, entry: Dict[str, Any]) -> None:
        """
        回填旧缓存条目缺失的状态机字段，保证实体规则读到完整结构。

        :param entry: 分组条目（原地修改）
        """
        title = entry.get("title")
        text = entry.get("text")
        if not entry.get("kind"):
            entry["kind"] = cls._kind_of(title, text)
        if not entry.get("ts"):
            try:
                entry["ts"] = datetime.strptime(
                    str(entry.get("time") or ""), "%Y-%m-%d %H:%M:%S"
                ).timestamp()
            except ValueError:
                entry["ts"] = time.time()
        entry.setdefault("pushed", False)
        if entry.get("eps") is None:
            entry["eps"] = cls._eps_of(title, text)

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
        self._remove_jobs(key)
        self._flush_group(key)
        if key in cache:
            # 实体组发送后可能仍保留继续等入库：任务已被移除，需重排
            rule = self._rule_by_key(key) or {}
            self._schedule_entity_jobs(key, int(rule.get("wait_minutes") or 0))
        return {"success": True, "message": "已立即发送该分组", "data": None}

    def _api_clear_group(self, key: str = "") -> Dict[str, Any]:
        """丢弃指定分组中未发送的消息。"""
        key = str(key or "")
        cache = getattr(self, "_cache", None) or {}
        if key not in cache:
            return {"success": False, "message": f"分组 {key} 不存在", "data": None}
        self._remove_jobs(key)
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
                          "同影视同季才合并",
                          color="primary",
                          hint="实体聚合：按「年份+季+片名」判定同一影视，同季多集会合并。"
                               "下载侧片名优先取正文「描述：」字段（缺则用「种子：」行片名），"
                               "入库侧取标题片名；种子为英文名而入库为中文名时不合并"
                               "（宁可少合不错合）",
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
                    suffix += " · 实体聚合（同影视同季）"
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
            # 实体组有下载时显示 6 小时兜底剩余时间
            download_ts = [
                item.get("ts") or 0
                for item in messages
                if isinstance(item, dict) and item.get("kind") == "download"
            ]
            if any(download_ts):
                left = int(min(t for t in download_ts if t) + TIMEOUT_HOURS * 3600 - now)
                remain_text += (
                    f"｜兜底剩余 {left // 3600} 小时 {left % 3600 // 60} 分"
                    if left > 0
                    else "｜兜底已到期"
                )
            preview: List[dict] = []
            for item in messages:
                if not isinstance(item, dict):
                    continue
                text = " ".join((item.get("text") or "").split())[:80]
                line = f"{item.get('time')}｜{item.get('title') or '-'}"
                if item.get("kind") == "download":
                    line += "｜[下载]"
                elif item.get("kind") == "library":
                    line += "｜[入库]"
                if item.get("pushed"):
                    line += "（已推送）"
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

        标题正则只查标题；正文正则先查正文、未命中再查标题
        （MoviePilot 模板「已入库」等标记只在标题，仅查正文会漏消息）。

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
        # 正文正则在正文未命中时再查标题：MoviePilot 默认模板里
        # 「已入库」等标记只出现在标题（正文是「类型：…」），仅查正文会漏掉入库消息
        if not NotifyExt._match_pattern(rule.get("text_pattern"), message.text, message.title):
            return False
        return True

    @staticmethod
    def _match_pattern(pattern: Optional[str], *values: Optional[str]) -> bool:
        """
        按正则匹配一个或多个字段（任一命中即通过），未配置正则时视为通过；
        非法正则不会命中，避免拦截正常消息。

        :param pattern: 正则表达式
        :param values: 待匹配文本（按顺序查找，任一命中即返回 True）
        :return: 命中或未配置时返回 True
        """
        if not pattern:
            return True
        try:
            return any(re.search(pattern, value or "") for value in values)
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
        开启实体聚合的规则再追加「年份+季+片名」实体键，保证只有
        同一年份同一季同名片名的消息才会合并。

        :param rule: 命中的规则
        :param message: 待聚合消息（实体模式下用于提取实体键）
        :return: 形如 ``<规则id>`` 或 ``<规则id>@<实体键>`` 的分组键
        """
        rule_id = str(rule.get("id") or rule.get("name") or "default")
        if rule.get("entity_mode") and message is not None:
            return f"{rule_id}@{self._entity_key(message)}"
        return rule_id

    @classmethod
    def _msg_kind(cls, message: Message) -> str:
        """
        判定消息种类：``download``（开始下载）或 ``library``（已入库）。

        :param message: 待判定的消息
        :return: ``download`` 或 ``library``
        """
        return cls._kind_of(message.title, message.text)

    @classmethod
    def _extract_meta(cls, message: Message) -> Tuple[str, str, str, List[int]]:
        """
        从消息中提取实体元信息（片名 / 年份 / 季 / 集号列表）。

        - 片名：下载侧优先取正文「描述：」字段，缺则取「种子：」行片名前缀，
          再缺用标题归一化兜底；入库侧取标题中年份/季集/「已入库」之前的段；
        - 年份：全文首个年份（下载消息种子年份排在发布时间之前，优先命中种子）；
        - 季：正文 ``SxxExx`` 优先、``Sxx`` 兜底，缺省 ``01``（两侧同缺省才相等）；
        - 集：``SxxExx`` 优先，下载侧缺则用「第N集」兜底，取全部命中。

        :param message: 待提取的消息
        :return: ``(片名, 年份, 季, 集号列表)``，提取不到的项为空串/空列表
        """
        title = message.title or ""
        text = f"{title}\n{message.text or ''}"
        kind = cls._msg_kind(message)
        # ---- 片名 ----
        show_title = ""
        if kind == "download":
            desc = DESC_TITLE_RE.search(message.text or "")
            if desc:
                show_title = desc.group(1).strip()
            if not show_title:
                seed = SEED_RE.search(message.text or "")
                if seed:
                    show_title = seed.group(1).strip()
        if not show_title:
            # 入库标题：「尚公主 (2026) S01 E14 已入库」→ 取 (年份)/季集/已入库 之前
            normalized = re.split(
                r"\s*[（(](?:19|20)\d{2}[）)]|\s+S\s*\d{1,2}(?=[Ee]\d|\s|已|$)|\s*已入库",
                title,
                maxsplit=1,
            )[0]
            show_title = normalized.strip()
        # ---- 年份 ----
        year_match = YEAR_RE.search(text)
        year = year_match.group(0) if year_match else ""
        # ---- 季（SxxExx 优先：下载侧只有 ``S01E14`` 连写形式）----
        season_match = SEASON_EP_RE.search(text) or SEASON_RE.search(text)
        season = f"{int(season_match.group(1)):02d}" if season_match else "01"
        # ---- 集号（可能多个，如 S01E14-E15）----
        eps: List[int] = []
        for match in SEASON_EP_RE.finditer(text):
            ep = int(match.group(2))
            if ep not in eps:
                eps.append(ep)
        if not eps:
            for match in CN_EP_RE.finditer(text):
                ep = int(match.group(1))
                if ep not in eps:
                    eps.append(ep)
        return show_title, year, season, eps

    @classmethod
    def _entity_key(cls, message: Message) -> str:
        """
        从消息中提取影视实体键：``<年份>-S<季>-<片名归一化>``。

        同年份、同季、同片名的消息才会归入一组（同影视同季多集合并）；
        片名提取不到时回退按归一化标题（宁可少合不错合），
        年份缺失记 ``0000``（两侧同缺失才相等）。

        :param message: 待提取的消息
        :return: 形如 ``2026-S01-尚公主`` 的实体键
        """
        show_title, year, season, _ = cls._extract_meta(message)
        normalized = TITLE_NORM_RE.sub("", (show_title or message.title or "").lower())
        if not normalized:
            normalized = "t" + TITLE_NORM_RE.sub("", (message.title or "").lower())
        return f"{year or '0000'}-S{season}-{normalized[:40] or '-'}"

    def _enqueue(self, rule: Dict[str, Any], message: Message) -> None:
        """
        把消息加入聚合分组，并排定该组的发送任务。

        普通规则：时间窗口以组内首条消息为准固定，组非空时不重复注册任务，
        避免消息持续到达时任务被反复重排导致窗口无限后推。

        实体聚合规则（``entity_mode``）：走静默窗口状态机——每条新消息都会
        重置静默计时（先 remove 旧任务再 add），并维护「首条下载起 6 小时」
        的兜底告警任务；下载与入库集号凑齐（D ⊆ L）时立即合并发送。

        :param rule: 命中的规则
        :param message: 待聚合消息
        """
        key = self._rule_key(rule, message)
        if rule.get("entity_mode"):
            self._enqueue_entity(rule, key, message)
            return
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

    def _enqueue_entity(self, rule: Dict[str, Any], key: str, message: Message) -> None:
        """
        实体聚合入组：写入带种类/集号的条目，先判入库齐，再重置静默窗口。

        判定顺序：
        1. 入库齐（D ⊆ L 且有未推送的匹配入库）→ 立即合并发送，不等静默；
        2. 未齐 → 重置静默窗口（remove 旧任务再 add），组内有下载则维持
           「首条下载起 6 小时」兜底任务。

        :param rule: 命中的规则
        :param key: 聚合分组键
        :param message: 待聚合消息
        """
        wait = int(rule.get("wait_minutes") or 0)
        kind = self._msg_kind(message)
        _, _, _, eps = self._extract_meta(message)
        now = time.time()
        snapshot = message.model_copy(deep=True).model_dump(mode="python")
        group = self._cache.setdefault(key, [])
        group.append(
            {
                "title": message.title,
                "text": message.text,
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "ts": now,
                "kind": kind,
                "eps": eps,
                "pushed": False,
                # 静默截止时间：每条新消息重置，供插件重启后恢复任务
                "deadline": now + wait * 60,
                "payload": snapshot,
            }
        )
        self.save_data(key="cache", value=self._cache)
        kind_label = "下载" if kind == "download" else "入库"
        ep_label = "、".join(f"E{ep}" for ep in eps) or "集号未知"
        rule_name = rule.get("name") or "未命名规则"
        _, _, entity = key.partition("@")
        group_label = f"{rule_name} / {entity}" if entity else rule_name
        self._log_event(
            "聚合入组",
            f"规则「{rule_name}」分组「{group_label}」｜{kind_label} {ep_label}"
            f"｜{self._message_summary(message)}｜组内 {len(group)} 条，"
            f"静默 {wait} 分钟（每条新消息重置窗口）",
        )
        # 下载与入库集号凑齐 → 立即合并发送，不再等静默
        if self._try_pair(key, wait):
            return
        # 未齐 → 重置静默窗口并维护 6 小时兜底任务
        self._schedule_entity_jobs(key, wait)

    def _job_id(self, key: str, suffix: str = "") -> str:
        """拼装分组对应的宿主任务 id（兜底任务追加 ``#to`` 后缀）。"""
        return f"{self.plugin_config_prefix}{key}{suffix}"

    def _remove_jobs(self, key: str, include_timeout: bool = True) -> None:
        """
        移除分组的宿主任务。宿主同 id 重复注册语义未知，一律先 remove 再 add。

        :param key: 聚合分组键
        :param include_timeout: 是否一并移除 6 小时兜底任务
        """
        remove_plugin_once_job(self.__class__.__name__, self._job_id(key))
        if include_timeout:
            remove_plugin_once_job(
                self.__class__.__name__, self._job_id(key, TO_JOB_SUFFIX)
            )

    def _schedule_entity_jobs(self, key: str, wait: int) -> None:
        """
        （重）排实体组的静默任务与 6 小时兜底任务。

        - 静默任务：先 remove 再 add，窗口从现在起重算——每条新消息到达即重置；
        - 兜底任务：以组内**首条下载**的时间为基准 +6 小时，重复排定不会后推；
        - 静默任务注册失败时立即按静默逻辑处理该组，不丢消息。

        :param key: 聚合分组键
        :param wait: 规则静默等待分钟数
        """
        group = self._cache.get(key) or []
        if not group:
            self._drop_group(key)
            return
        now = time.time()
        deadline = now + wait * 60
        for item in group:
            item["deadline"] = deadline
        # ---- 静默任务：remove 后重新 add = 窗口重置 ----
        remove_plugin_once_job(self.__class__.__name__, self._job_id(key))
        scheduled = add_plugin_once_job(
            plugin_id=self.__class__.__name__,
            job_id=self._job_id(key),
            func=self._flush_group,
            name=f"{self.plugin_name} 聚合发送 {key}",
            delay_seconds=max(1, wait * 60),
            func_kwargs={"key": key, "mode": "silent"},
        )
        # ---- 6 小时兜底：仅组内有下载时维持，基准为首条下载时间 ----
        remove_plugin_once_job(
            self.__class__.__name__, self._job_id(key, TO_JOB_SUFFIX)
        )
        download_ts = [
            item.get("ts") or 0
            for item in group
            if item.get("kind") == "download"
        ]
        if any(download_ts):
            add_plugin_once_job(
                plugin_id=self.__class__.__name__,
                job_id=self._job_id(key, TO_JOB_SUFFIX),
                func=self._flush_group,
                name=f"{self.plugin_name} 下载入库兜底 {key}",
                delay_seconds=max(
                    1, int(min(t for t in download_ts if t) + TIMEOUT_HOURS * 3600 - now)
                ),
                func_kwargs={"key": key, "mode": "timeout"},
            )
        self.save_data(key="cache", value=self._cache)
        if not scheduled:
            logger.warning(f"通知扩展：静默任务注册失败，立即按静默逻辑处理分组 {key}")
            self._flush_group(key, mode="silent")

    def _drop_group(self, key: str) -> None:
        """清空并遗忘一个聚合分组，同时移除其全部任务。"""
        self._cache.pop(key, None)
        self.save_data(key="cache", value=self._cache)
        self._remove_jobs(key)

    @staticmethod
    def _kind_of(title: Optional[str], text: Optional[str]) -> str:
        """
        按文本标记判定消息种类（标题+正文合并判断）：含「已入库」→ ``library``；
        否则含「种子：」→ ``download``；都未命中兜底 ``download``。

        :param title: 消息标题
        :param text: 消息正文
        :return: ``download`` 或 ``library``
        """
        combined = f"{title or ''}\n{text or ''}"
        if "已入库" in combined:
            return "library"
        if re.search(r"种子[：:]", combined):
            return "download"
        return "download"

    @staticmethod
    def _eps_of(title: Optional[str], text: Optional[str]) -> List[int]:
        """从标题+正文中提取全部集号（``SxxExx`` 优先，「第N集」兜底）。"""
        combined = f"{title or ''}\n{text or ''}"
        eps: List[int] = []
        for match in SEASON_EP_RE.finditer(combined):
            ep = int(match.group(2))
            if ep not in eps:
                eps.append(ep)
        if not eps:
            for match in CN_EP_RE.finditer(combined):
                ep = int(match.group(1))
                if ep not in eps:
                    eps.append(ep)
        return eps

    @staticmethod
    def _range_text(eps: List[int]) -> str:
        """
        把集号列表渲染成范围文本：连续段合并、非连续枚举。

        :param eps: 集号列表，如 ``[14, 15]``、``[14, 16]``
        :return: 形如 ``E14-E15`` 或 ``E14、E16`` 的文本
        """
        ordered = sorted(set(eps))
        parts: List[str] = []
        start = prev = ordered[0]
        for ep in ordered[1:]:
            if ep == prev + 1:
                prev = ep
                continue
            parts.append(f"E{start}-E{prev}" if prev > start else f"E{start}")
            start = prev = ep
        parts.append(f"E{start}-E{prev}" if prev > start else f"E{start}")
        return "、".join(parts)

    @staticmethod
    def _group_state(group: List[Dict[str, Any]]) -> Tuple[List[dict], List[dict], set, set]:
        """
        切分组内条目并汇总集号集合。

        :param group: 分组条目列表
        :return: ``(下载条目, 入库条目, D 集号集合, L 集号集合)``
        """
        downloads = [e for e in group if e.get("kind") == "download"]
        libraries = [e for e in group if e.get("kind") == "library"]
        d_eps: set = set()
        for entry in downloads:
            d_eps.update(entry.get("eps") or [])
        l_eps: set = set()
        for entry in libraries:
            l_eps.update(entry.get("eps") or [])
        return downloads, libraries, d_eps, l_eps

    def _try_pair(self, key: str, wait: int) -> bool:
        """
        入库齐判定：下载集号 D 非空、D ⊆ L 且存在未推送的匹配入库条目时
        立即合并发送（不再等静默），返回 True。

        - 有未推送下载 → 标题后缀「已下载并入库」；下载全部已推过 → 「入库」；
        - 正文 = 匹配入库条目正文（单条原样紧跟，多条编号列出）；
        - 发送后移除匹配入库 + 全部下载条目；多余入库留组按纯入库静默继续；
        - D ⊆ L 但无未推送入库（乱序边角）→ 不消费下载，交由静默规则处理。

        :param key: 聚合分组键
        :param wait: 规则静默等待分钟数
        :return: 已合并发送返回 True
        """
        group = self._cache.get(key) or []
        downloads, libraries, d_eps, l_eps = self._group_state(group)
        if not downloads or not d_eps or not l_eps or not d_eps.issubset(l_eps):
            return False
        matched = [e for e in libraries if set(e.get("eps") or []) & d_eps]
        unpushed_matched = [e for e in matched if not e.get("pushed")]
        if not unpushed_matched:
            # 入库此前已单独推送过：不重复发，也不消费下载（静默规则接管）
            return False
        unpushed_downloads = [e for e in downloads if not e.get("pushed")]
        # 标题：取首条未推送入库的标题，替换集号范围与「已入库」后缀
        base_title = unpushed_matched[0].get("title") or ""
        matched_eps: List[int] = []
        for entry in matched:
            for ep in entry.get("eps") or []:
                if ep not in matched_eps:
                    matched_eps.append(ep)
        title = base_title
        if re.search(r"E\s*\d{1,3}", title):
            title = re.sub(r"E\s*\d{1,3}", self._range_text(matched_eps), title, count=1)
        suffix = "已下载并入库" if unpushed_downloads else "入库"
        if "已入库" in title:
            title = re.sub(r"\s*已入库", suffix, title)
        else:
            title = f"{title}{suffix}"
        # 正文：单条入库正文原样紧跟，多条编号列出
        if len(unpushed_matched) == 1:
            body = unpushed_matched[0].get("text") or ""
        else:
            body = "\n".join(
                f"{index}. {entry.get('text') or ''}"
                for index, entry in enumerate(unpushed_matched, 1)
            )
        base_payload = unpushed_matched[0].get("payload") or {}
        # 发送失败也推进状态（失败已记入插件日志，沿用旧版丢弃语义，避免死组）
        self._send_payload(
            key,
            base_payload,
            title,
            body,
            event="下载入库合并",
            detail=(
                f"分组「{title}」｜下载 {len(downloads)} 条"
                f"（{len(unpushed_downloads)} 条本次合并，其余已推送过），"
                f"入库匹配 {len(matched)} 条"
            ),
        )
        # 移除匹配入库 + 全部下载条目，多余入库留组
        remove_ids = {id(e) for e in matched} | {id(e) for e in downloads}
        group[:] = [e for e in group if id(e) not in remove_ids]
        if not group:
            self._drop_group(key)
            return True
        self.save_data(key="cache", value=self._cache)
        # 残留条目为多余入库 → 按纯入库静默继续，下载已消费完，撤掉兜底任务
        self._schedule_entity_jobs(key, wait)
        return True

    def _flush_group(self, key: str, mode: str = "silent") -> None:
        """
        处理一个聚合分组：普通规则合并发送；实体规则按状态机分派。

        :param key: 聚合分组键
        :param mode: ``silent``（静默到期）或 ``timeout``（6 小时兜底）
        """
        rule = self._rule_by_key(key) or {}
        if rule.get("entity_mode"):
            self._flush_entity(key, mode)
            return
        # ---- 普通规则：合并组内全部消息（固定窗口语义）----
        messages = self._cache.pop(key, [])
        if not messages:
            self._remove_jobs(key, include_timeout=False)
            return
        self.save_data(key="cache", value=self._cache)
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
        self._send_payload(
            key,
            messages[-1].get("payload") or {},
            merged_title,
            merged_text,
            event="合并发送",
            detail=f"分组「{merged_title}」｜时间窗口 {window}",
        )

    def _flush_entity(self, key: str, mode: str = "silent") -> None:
        """
        实体组状态机分派（静默到期 / 6 小时兜底）。

        silent 决策树：
        - 未推送下载 ≥2 → 推下载聚合（条目标已推送，组保留继续等入库）；
        - 未推送下载 ==1 → 不推，继续等入库（6 小时兜底接管）；
        - 无下载（纯入库）→ 合并推送入库通知（单条原样 / 多条集号范围合并），清组；
        - 下载已全推、入库未齐 → 继续等（不重排静默，靠新消息或兜底接管）。

        timeout（硬截止）：
        - 组内有下载条目 → 推「下载异常」告警（正文附组内下载通知），清组；
        - 组内只有入库残留 → 降级按 silent 处理。

        :param key: 聚合分组键
        :param mode: ``silent`` 或 ``timeout``
        """
        group = self._cache.get(key) or []
        if not group:
            self._drop_group(key)
            return
        rule = self._rule_by_key(key) or {}
        wait = int(rule.get("wait_minutes") or 0)
        downloads, _, _, _ = self._group_state(group)
        if mode == "timeout":
            if downloads:
                self._push_alert(key, group, downloads)
                return
            # 组内只剩入库残留（下载已消费完）→ 降级按静默处理
        unpushed_downloads = [e for e in downloads if not e.get("pushed")]
        if len(unpushed_downloads) >= 2:
            self._push_download_agg(key, unpushed_downloads)
            return
        if len(unpushed_downloads) == 1:
            # 仅 1 条下载：继续等入库，由 6 小时兜底任务接管，不重排静默
            return
        if not downloads:
            # 纯入库：合并推送后清组
            self._push_library_group(key, group, wait)
            return
        # 下载已全部推送、入库未齐 → 继续等待（新入库到达时重置静默）
        if all(e.get("pushed") for e in group):
            # 无待处理条目：防御性清理
            self._drop_group(key)

    def _send_payload(
        self,
        key: str,
        base: Dict[str, Any],
        title: str,
        text: str,
        event: str,
        detail: str,
    ) -> bool:
        """
        以组内条目的消息快照为底，改写标题/正文后经 ``ChainBase`` 下发。

        :param key: 聚合分组键（用于 source 标记）
        :param base: 条目的消息 payload 快照
        :param title: 合并后的标题
        :param text: 合并后的正文
        :param event: 插件日志事件名
        :param detail: 插件日志详情
        :return: 发送成功返回 True
        """
        payload = dict(base or {})
        payload["title"] = title
        payload["text"] = text
        payload["image"] = None
        payload["source"] = f"notifyext:{key}"
        try:
            self._passing = True
            ChainBase().post_message(Message(**payload))
            self._log_event(event, detail)
            return True
        except Exception as err:
            logger.error(f"通知扩展：聚合消息发送失败：{err}")
            self._log_event("发送失败", f"分组「{title}」｜{err}")
            return False
        finally:
            self._passing = False

    def _push_download_agg(self, key: str, downloads: List[Dict[str, Any]]) -> None:
        """
        静默到期：推送下载聚合通知，条目标已推送，**组保留**继续等入库。

        标题：种子行片名前缀 + 季集范围（``下载Tigers Sniff the Rose 2026 S01E14-E15``）；
        缺种子行回退 ``下载 <实体键>``。正文按条目编号列出标题+正文。

        :param key: 聚合分组键
        :param downloads: 未推送的下载条目列表
        """
        eps: List[int] = []
        for entry in downloads:
            for ep in entry.get("eps") or []:
                if ep not in eps:
                    eps.append(ep)
        season = self._season_of_entry(downloads[0])
        seed = SEED_RE.search(downloads[0].get("text") or "")
        entity = key.partition("@")[2]
        if seed and eps:
            title = f"下载{seed.group(1).strip()} S{season}{self._range_text(eps)}"
        else:
            title = f"下载 {entity}"
        lines = ["下载聚合：", ""]
        for index, entry in enumerate(downloads, 1):
            lines.append(f"{index}. {entry.get('title') or ''}")
            text = (entry.get("text") or "").replace("\n", " / ")
            if text:
                lines.append(f"   {text}")
        self._send_payload(
            key,
            downloads[-1].get("payload") or {},
            title,
            "\n".join(lines),
            event="下载聚合",
            detail=f"分组「{title}」｜{len(downloads)} 条下载通知已推送，组保留等待入库",
        )
        # 发送失败也推进状态（失败已记入插件日志，沿用旧版丢弃语义，避免死组）
        for entry in downloads:
            entry["pushed"] = True
        self.save_data(key="cache", value=self._cache)

    def _push_library_group(
        self, key: str, group: List[Dict[str, Any]], wait: int
    ) -> None:
        """
        静默到期且组内无下载：合并推送入库通知后清组。

        - 单条：原样推送原标题/正文；
        - 多条：标题取首条替换集号范围 + 「已入库」→「入库」
          （``玉簟秋 (2026) S01 E29-E30入库``），正文编号列出；
        - 缺集号或标题无集号标记：回退原合并格式（规则名 + 实体 + 共 N 条）。

        :param key: 聚合分组键
        :param group: 分组条目列表
        :param wait: 规则静默等待分钟数（回退格式的时间窗口显示）
        """
        unpushed = [e for e in group if not e.get("pushed")]
        if not unpushed:
            self._drop_group(key)
            return
        title = ""
        body = ""
        if len(unpushed) == 1:
            title = unpushed[0].get("title") or ""
            body = unpushed[0].get("text") or ""
        else:
            eps: List[int] = []
            for entry in unpushed:
                for ep in entry.get("eps") or []:
                    if ep not in eps:
                        eps.append(ep)
            base_title = unpushed[0].get("title") or ""
            if (
                eps
                and re.search(r"E\s*\d{1,3}", base_title)
                and "已入库" in base_title
            ):
                title = re.sub(
                    r"E\s*\d{1,3}", self._range_text(eps), base_title, count=1
                )
                title = re.sub(r"\s*已入库", "入库", title)
                body = "\n".join(
                    f"{index}. {entry.get('text') or ''}"
                    for index, entry in enumerate(unpushed, 1)
                )
            else:
                # 回退原合并格式（缺集号 / 标题无集号标记）
                base, _, entity = key.partition("@")
                rule = self._rule_by_key(key) or {}
                label = str(rule.get("name") or base)
                window = (
                    f"{unpushed[0].get('time')} ~ {unpushed[-1].get('time')}"
                    f"（{wait} 分钟）"
                )
                title = (
                    f"{label} {entity} 共 {len(unpushed)} 条通知"
                    if entity
                    else f"{label} 共 {len(unpushed)} 条通知"
                )
                lines = ["聚合通知：", f"时间窗口：{window}", ""]
                for index, entry in enumerate(unpushed, 1):
                    lines.append(f"{index}. {entry.get('title') or ''}")
                    text = (entry.get("text") or "").replace("\n", " / ")
                    if text:
                        lines.append(f"   {text}")
                body = "\n".join(lines)
        self._send_payload(
            key,
            unpushed[-1].get("payload") or {},
            title,
            body,
            event="入库聚合",
            detail=f"分组「{title}」｜{len(unpushed)} 条入库通知合并推送",
        )
        # 发送失败也推进状态（失败已记入插件日志，沿用旧版丢弃语义，避免死组）
        # 已全部推送 → 清组（组内无下载，直接丢弃含已推送的全部条目）
        self._drop_group(key)

    def _push_alert(
        self, key: str, group: List[Dict[str, Any]], downloads: List[Dict[str, Any]]
    ) -> None:
        """
        6 小时兜底：推送「下载异常」告警，正文附组内全部下载通知，随后清组。

        :param key: 聚合分组键
        :param group: 分组条目列表
        :param downloads: 组内的下载条目
        """
        entity = key.partition("@")[2]
        title = f"下载异常（{entity}）：长时间未下载完成入库，请检查下载器"
        lines = ["以下下载通知长时间未等到入库：", ""]
        for index, entry in enumerate(downloads, 1):
            lines.append(f"{index}. {entry.get('title') or ''}")
            text = (entry.get("text") or "").replace("\n", " / ")
            if text:
                lines.append(f"   {text}")
        self._send_payload(
            key,
            downloads[-1].get("payload") or {},
            title,
            "\n".join(lines),
            event="兜底告警",
            detail=(
                f"分组「{entity}」自首条下载起超过 {TIMEOUT_HOURS} 小时未凑齐入库，"
                f"附 {len(downloads)} 条下载通知告警"
            ),
        )
        # 发送失败也清组（失败已记入插件日志，避免组无任务挂死）
        self._drop_group(key)

    @classmethod
    def _season_of_entry(cls, entry: Dict[str, Any]) -> str:
        """
        从缓存条目标题/正文提取季号（供下载聚合标题使用）。

        不重建完整元信息：payload 快照直接 ``Message(**...)`` 有异常风险，
        且此处只需要季号，缺省 ``01``。

        :param entry: 分组条目
        :return: 季号字符串
        """
        payload = entry.get("payload") or {}
        text = f"{entry.get('title') or ''}\n{payload.get('text') or entry.get('text') or ''}"
        match = SEASON_EP_RE.search(text) or SEASON_RE.search(text)
        return match.group(1) if match else "01"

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
        """停止服务：清理聚合任务（含 6 小时兜底），聚合缓存保留以便恢复。"""
        for key in list((getattr(self, "_cache", None) or {}).keys()):
            self._remove_jobs(key)
