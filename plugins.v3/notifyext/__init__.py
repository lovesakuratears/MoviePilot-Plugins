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
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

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

    # 私有属性
    _enabled = False
    _rules: List[Dict[str, Any]] = []
    _passing = False
    _cache: Dict[str, List[Dict[str, Any]]] = {}

    def init_plugin(self, config: dict = None) -> None:
        """读取插件配置并恢复未发送的聚合消息。"""
        self.stop_service()
        self._cache = {}
        self._rules = []
        self._enabled = False
        if not config:
            return
        self._enabled = bool(config.get("enabled"))
        self._rules = self._normalize_rules(config.get("rules"))

    def get_state(self) -> bool:
        """返回插件启用状态。"""
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """本插件不注册远程命令。"""
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        """本插件不注册后端 API。"""
        return []

    def get_form(self) -> Tuple[Optional[List[dict]], Dict[str, Any]]:
        """返回插件配置表单与默认配置。"""
        msgtype_options = [
            {"title": item.value, "value": item.value} for item in MessageType
        ]
        action_options = [
            {"title": "直接拦截（不发送）", "value": ACTION_BLOCK},
            {"title": "聚合后发送", "value": ACTION_AGGREGATE},
        ]
        form = [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VAlert",
                        "props": {
                            "type": "info",
                            "variant": "tonal",
                            "class": "mb-3",
                            "text": "命中规则的消息会在发送前被处理：选择「直接拦截」时不推送但仍写入消息中心；"
                                    "选择「聚合后发送」时先暂存，等待时间结束后把同一规则的消息合并成一条发送。",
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
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "rules.mtype",
                                            "label": "通知类型（留空表示全部）",
                                            "items": msgtype_options,
                                            "item_title": "title",
                                            "item_value": "value",
                                            "clearable": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "rules.ctype",
                                            "label": "内容类型（留空表示全部）",
                                            "items": [
                                                {"title": item.value, "value": item.name}
                                                for item in NotificationType
                                            ],
                                            "item_title": "title",
                                            "item_value": "value",
                                            "clearable": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "rules.title_pattern",
                                            "label": "标题正则（留空表示不限制）",
                                            "placeholder": "例如：种子下载失败",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "rules.text_pattern",
                                            "label": "正文正则（留空表示不限制）",
                                            "placeholder": "例如：无法打开链接",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "rules.action",
                                            "label": "处理方式",
                                            "items": action_options,
                                            "item_title": "title",
                                            "item_value": "value",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "rules.wait_minutes",
                                            "label": "聚合等待时间（分钟）",
                                            "type": "number",
                                            "hint": "仅聚合方式使用，0 表示按拦截处理",
                                            "persistent_hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "rules.name",
                                            "label": "规则名称（用于区分聚合分组）",
                                            "placeholder": "例如：下载失败",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "rules.enabled",
                                            "label": "启用该规则",
                                            "color": "primary",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                ],
            }
        ]
        model = {
            "enabled": False,
            "rules": self._default_rule(),
        }
        return form, model

    def get_page(self) -> Optional[List[dict]]:
        """返回插件详情页，展示当前规则与聚合缓存。"""
        if not self._enabled:
            return [
                {
                    "component": "VAlert",
                    "props": {"type": "warning", "text": "插件未启用"},
                }
            ]
        rule_rows = []
        for rule in self._rules:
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
                                    "component": "span",
                                    "text": " 标题/正文正则："
                                            f"{rule.get('title_pattern') or '-'} / "
                                            f"{rule.get('text_pattern') or '-'}"
                                            f"；处理方式：{rule.get('action')}"
                                            f"；等待：{rule.get('wait_minutes')} 分钟",
                                },
                            ],
                        }
                    ],
                }
            )
        pages = [
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "class": "mb-3",
                    "text": f"已启用 {sum(1 for rule in self._rules if rule.get('enabled'))} 条规则，"
                            f"当前聚合缓存 {len(self._cache)} 组。",
                },
            }
        ]
        if rule_rows:
            pages.append({"component": "VCard", "props": {"variant": "outlined"}, "content": rule_rows})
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
        if not self._enabled or message is None:
            return None
        # 插件自身重新下发合并消息时不再二次处理，避免递归
        if self._passing:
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
        for rule in self._rules:
            if not rule.get("enabled") or not self._rule_matches(rule, message):
                continue
            action = rule.get("action") or ACTION_BLOCK
            if action == ACTION_AGGREGATE and self._aggregate_enabled(rule):
                self._enqueue(rule, message)
                return True
            logger.info(f"通知扩展：规则「{rule.get('name')}」已拦截消息 {message.title}")
            return True
        return None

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

    def _rule_key(self, rule: Dict[str, Any]) -> str:
        """返回规则的聚合分组键。"""
        return str(rule.get("name") or rule.get("title_pattern") or "default")

    def _enqueue(self, rule: Dict[str, Any], message: Message) -> None:
        """
        把消息加入聚合分组，并重新排定该组的发送任务。

        :param rule: 命中的规则
        :param message: 待聚合消息
        """
        key = self._rule_key(rule)
        wait = int(rule.get("wait_minutes") or 0)
        snapshot = message.model_copy(deep=True).model_dump(mode="python")
        group = self._cache.setdefault(key, [])
        group.append(
            {
                "title": message.title,
                "text": message.text,
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "payload": snapshot,
            }
        )
        self.save_data(key="cache", value=self._cache)
        scheduled = add_plugin_once_job(
            plugin_id=self.__class__.__name__,
            job_id=f"{self.plugin_config_prefix}{key}",
            func=self._flush_group,
            name=f"{self.plugin_name} 聚合发送 {key}",
            delay_seconds=wait * 60,
            func_kwargs={"key": key},
        )
        if not scheduled:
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
        merged_title = f"{key} 共 {len(messages)} 条通知"
        lines = ["聚合通知：", f"时间窗口：{messages[0]['time']} ~ {messages[-1]['time']}（{wait} 分钟）", ""]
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
        except Exception as err:
            logger.error(f"通知扩展：聚合消息发送失败：{err}")
        finally:
            self._passing = False

    def _rule_by_key(self, key: str) -> Optional[Dict[str, Any]]:
        """按分组键查找规则。"""
        for rule in self._rules:
            if self._rule_key(rule) == key:
                return rule
        return None

    @staticmethod
    def _default_rule() -> Dict[str, Any]:
        """返回表单默认规则。"""
        return {
            "name": "下载失败",
            "enabled": False,
            "mtype": MessageType.Manual.value,
            "ctype": "",
            "title_pattern": "种子下载失败",
            "text_pattern": "",
            "action": ACTION_BLOCK,
            "wait_minutes": 0,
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
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                wait_minutes = int(item.get("wait_minutes") or 0)
            except (TypeError, ValueError):
                wait_minutes = 0
            rules.append(
                {
                    "name": str(item.get("name") or "未命名规则").strip(),
                    "enabled": bool(item.get("enabled")),
                    "mtype": str(item.get("mtype") or "").strip(),
                    "ctype": str(item.get("ctype") or "").strip(),
                    "title_pattern": str(item.get("title_pattern") or "").strip(),
                    "text_pattern": str(item.get("text_pattern") or "").strip(),
                    "action": ACTION_AGGREGATE if item.get("action") == ACTION_AGGREGATE else ACTION_BLOCK,
                    "wait_minutes": max(0, wait_minutes),
                }
            )
        return rules

    def stop_service(self) -> None:
        """停止服务：清理聚合任务，聚合缓存保留以便恢复。"""
        if self._cache:
            for key in list(self._cache.keys()):
                remove_plugin_once_job(
                    self.__class__.__name__,
                    f"{self.plugin_config_prefix}{key}",
                )
