"""QQ增强2 插件入口：hook 注册、模块装配。

功能：
1. 感知层：im_message(LOW) 收集他人事件 → event_store；llm_request(LOW) 注入环境摘要。
2. 唤醒层：唤醒级事件 → wake_scheduler.trigger() → 进入会话 buffer（批次合并）。
3. 撤回/贴表情改写：llm_request 阶段在原文后追加标注。
4. 工具层：qq_profile / qq_group_profile。

优先级说明：
- im_message 用 LOW(-50)：在 S/Z/anti-harass/QQ增强1（HIGH 及以上）之后执行，
  避免同优先级时执行顺序不确定。
- llm_request 用 LOW：最后注入，保证环境摘要位于 user_prompt 最前。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
import uuid
from pathlib import Path
from typing import Optional

from core.plugin import BasePlugin, PluginContext, logger, on, Priority
from core.chat.message_utils import KiraMessageBatchEvent, KiraMessageEvent
from core.provider import LLMRequest
from core.prompt_manager import Prompt

from .qq_core.event_normalizer import QQEvent, normalize_notice, involves_self, E_POKE, E_EMOJI_LIKE, E_BAN, E_UNBAN, E_MEMBER_DECREASE, E_RECALL, E_TITLE, E_CARD, E_ADMIN, E_PROFILE_LIKE_SELF, E_KICKED_SELF, E_TITLE_SELF
from .qq_core.profile_like_poller import (
    MIN_POLL_SECONDS,
    PARSE_OK,
    PARSE_SWITCH_LIKE_ME,
    PARSE_UNSUPPORTED,
    ProfileLikePoller,
    extract_profile_like_users,
)
from .qq_core.event_store import EventStore
from .qq_core.env_renderer import (render_env_summary, filter_env_events,
                                   prune_expiry_announced)
from .qq_core.wake_scheduler import WakeScheduler
from .qq_core.message_locator import MessageLocator
from .qq_core.adapter_bind import resolve_adapter
from .qq_core.recall_rewriter import RecallRewriter
from .qq_core.session_pick import pick_like_sid, remember_session
from .qq_core.emoji_rewriter import EmojiRewriter
from .qq_core.name_resolver import NameResolver
from .qq_core import request_events
from .qq_core.migrations import migrate_poke_action_default
from .qq_core.request_center import (
    KIND_FRIEND,
    KIND_GROUP_INVITE,
    KIND_GROUP_JOIN,
    RequestCenter,
    fill_from_ignored_notifies,
    normalize_event,
    normalize_system_msg,
)
from .qq_core.request_router import pick_request_sid
from .tools.qq_profile import QQProfileTool
from .tools.qq_group_profile import QQGroupProfileTool
from .tools.qq_request import QQRequestTool

# 数值配置安全转换（用户手改配置 / WebUI 存成字符串时不崩）
from .qq_core.fmt import safe_int as _safe_int, safe_float as _safe_float

_INVALID_IDS = frozenset({"", "0", "none", "null"})
_UNSET = object()


def _valid_qq(value) -> str:
    """QQ 号归一化：0/None/null/空串都不是有效用户。"""
    text = str(value or "").strip()
    return "" if text.lower() in _INVALID_IDS else text


def _valid_target_sid(sid) -> bool:
    """校验 adapter:gm/dm:id，拒绝 None/0/空 的会话。"""
    parts = str(sid or "").split(":")
    return (
        len(parts) == 3
        and bool(parts[0])
        and parts[1] in ("gm", "dm")
        and bool(parts[2])
        and parts[2].lower() not in _INVALID_IDS
    )


def _as_list(value) -> list[str]:
    """配置里的 list 字段容错：list / 逗号或换行分隔的字符串 → 去空字符串列表。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(v).strip() for v in value if str(v).strip()]
    text = str(value).strip()
    if not text:
        return []
    for sep in ("\n", ",", "，", ";", "；", " "):
        text = text.replace(sep, ",")
    return [part.strip() for part in text.split(",") if part.strip()]


class QQEnhance2Plugin(BasePlugin):
    """QQ增强2 主插件类。"""

    def __init__(self, ctx: PluginContext, cfg: dict):
        super().__init__(ctx, cfg)

        # 配置
        self.collect_poke = self.plugin_cfg.get("collect_poke", True)
        self.collect_emoji_like = self.plugin_cfg.get("collect_emoji_like", True)
        self.collect_emoji_like_env = self.plugin_cfg.get("collect_emoji_like_env", False)
        self.collect_group_ban = self.plugin_cfg.get("collect_group_ban", True)
        # 自己的禁言/解禁操作（两个独立开关，默认关；给"自动禁言系统"复盘用）
        self.collect_self_ban = self.plugin_cfg.get("collect_self_ban", False)
        self.collect_self_unban = self.plugin_cfg.get("collect_self_unban", False)
        self.collect_recall = self.plugin_cfg.get("collect_recall", True)
        self.collect_member_decrease = self.plugin_cfg.get("collect_member_decrease", True)
        self.collect_title = self.plugin_cfg.get("collect_title", False)
        self.collect_card_admin = self.plugin_cfg.get("collect_card_admin", False)

        self.wake_self_emoji = self.plugin_cfg.get("wake_self_emoji", True)
        self.wake_self_emoji_cooldown = _safe_int(
            self.plugin_cfg.get("wake_self_emoji_cooldown"), 10)
        self.wake_emoji_merge_seconds = _safe_int(
            self.plugin_cfg.get("wake_emoji_merge_seconds"), 5)
        self.wake_others_emoji = self.plugin_cfg.get("wake_others_emoji", False)
        # 数值配置用安全转换：用户手改配置文件或 WebUI 存成字符串时不应崩
        self.wake_others_emoji_cooldown = _safe_int(
            self.plugin_cfg.get("wake_others_emoji_cooldown"), 20)
        self.wake_profile_like = self.plugin_cfg.get("wake_profile_like", True)
        self.profile_like_dm_only = self.plugin_cfg.get(
            "profile_like_dm_only", False)
        self.profile_like_poll_seconds = _safe_int(
            self.plugin_cfg.get("profile_like_poll_seconds"), 15)
        if 0 < self.profile_like_poll_seconds < MIN_POLL_SECONDS:
            self.profile_like_poll_seconds = MIN_POLL_SECONDS
        self.wake_title = self.plugin_cfg.get("wake_title", True)
        self.wake_kicked = self.plugin_cfg.get("wake_kicked", True)
        self.wake_member_decrease = self.plugin_cfg.get("wake_member_decrease", True)
        self.profile_like_merge_window_seconds = _safe_int(
            self.plugin_cfg.get("profile_like_merge_window_seconds"), 10)
        self.wake_quiet_hours = self.plugin_cfg.get("wake_quiet_hours", "") or ""
        self.wake_max_per_hour = _safe_int(self.plugin_cfg.get("wake_max_per_hour"), 60)

        self.perceive_window_seconds = _safe_int(self.plugin_cfg.get("perceive_window_seconds"), 900)
        self.perceive_max_events = _safe_int(self.plugin_cfg.get("perceive_max_events"), 20)
        self.perceive_max_per_type = _safe_int(self.plugin_cfg.get("perceive_max_per_type"), 6)
        self.env_max_chars = _safe_int(self.plugin_cfg.get("env_max_chars"), 800)
        self.env_show_time = self.plugin_cfg.get("env_show_time", True)
        self.env_fresh_seconds = _safe_int(self.plugin_cfg.get("env_fresh_seconds"), 300)
        self.env_slow_seconds = _safe_int(self.plugin_cfg.get("env_slow_seconds"), 900)
        self.env_inject_min_interval = _safe_int(self.plugin_cfg.get("env_inject_min_interval"), 0)
        self.env_ttl_hours = _safe_int(self.plugin_cfg.get("env_ttl_hours"), 24)

        self.recall_rewrite = self.plugin_cfg.get("recall_rewrite", True)
        self.recall_show_content = self.plugin_cfg.get("recall_show_content", True)

        self.tools_profile = self.plugin_cfg.get("tools_profile", True)
        # 申请/关系工具 qq_request 的总开关（默认关：只通知，不处理）
        self.tools_request = self.plugin_cfg.get("tools_request", False)
        # 资料工具是否显示详细信息（年龄/生日/地区/群等级等）；关闭只显示基础字段
        self.profile_detail = self.plugin_cfg.get("profile_detail", True)

        # ---- 请求中心（好友申请 / 加群申请 / 群邀请）----
        # 功能开关：一个开关同时管"感知 + 通知 + 审批"（用户 2026-11-29 拍板）
        self.request_friend = self.plugin_cfg.get("request_friend", False)
        self.request_group_join = self.plugin_cfg.get("request_group_join", False)
        self.request_group_invite = self.plugin_cfg.get("request_group_invite", False)
        self.delete_friend_enabled = self.plugin_cfg.get("delete_friend", False)
        self.leave_group_enabled = self.plugin_cfg.get("leave_group", False)
        # 处理方式
        self.request_auto_handle = self.plugin_cfg.get("request_auto_handle", True)
        self.request_ask_owner = self.plugin_cfg.get("request_ask_owner", True)
        # 通知落点
        self.request_notify_sessions = self.plugin_cfg.get("request_notify_sessions", [])
        self.request_notify_sessions = _as_list(self.request_notify_sessions)
        self.request_priority_users = self.plugin_cfg.get("request_priority_users", [])
        self.request_priority_users = _as_list(self.request_priority_users)
        # 询问目标（QQ 或完整 sid）
        self.request_owner_sessions = self.plugin_cfg.get("request_owner_sessions", [])
        self.request_owner_sessions = _as_list(self.request_owner_sessions)
        self.request_poll_seconds = _safe_int(
            self.plugin_cfg.get("request_poll_seconds"), 120)
        self.avatar_describe = self.plugin_cfg.get("avatar_describe", True)
        self.avatar_desc_prompt = self.plugin_cfg.get("avatar_desc_prompt", "") or ""
        self.avatar_desc_timeout = _safe_float(self.plugin_cfg.get("avatar_desc_timeout"), 20.0)
        self.avatar_desc_cache_seconds = _safe_int(
            self.plugin_cfg.get("avatar_desc_cache_seconds"), 60)

        self.resolve_nickname = self.plugin_cfg.get("resolve_nickname", True)
        self.resolve_cache_seconds = _safe_int(
            self.plugin_cfg.get("resolve_cache_seconds"), 10)
        self.recall_in_env = self.plugin_cfg.get("recall_in_env", False)
        # 默认值与 schema.json 保持一致（框架会注入 schema 默认值，这里只是兜底）
        self.wake_hint = self.plugin_cfg.get(
            "wake_hint",
            "可随手用工具互动（回贴表情、回赞等）；别刷屏，也可以不回应。",
        ) or ""
        self.poke_action_text = self.plugin_cfg.get("poke_action_text", True)
        self.debug_log = self.plugin_cfg.get("debug_log", False)

        # 运行时组件
        self.adapter = None
        self.self_id = ""
        self._adapters: dict[str, tuple] = {}   # adapter_name → (adapter, self_id)
        self.store: Optional[EventStore] = None
        self.wake_scheduler: Optional[WakeScheduler] = None
        self.locator: Optional[MessageLocator] = None
        self.emoji_rewriter: Optional[EmojiRewriter] = None
        self.name_resolver: Optional[NameResolver] = None
        self.recall_rewriter: Optional[RecallRewriter] = None
        self._last_env_inject: dict[str, float] = {}  # sid → 上次注入时间
        # 已"补报到期"的禁言事件（eid → 首次补报时间）：只补一次，之后不再渲染
        self._ban_expiry_announced: dict[str, float] = {}
        # 用户最近活跃的会话：(adapter_name, uid) → {sid: 最后活跃时间}
        # 用于 profile_like 这种"没有 group_id 的 notice"：协议端不告诉我们是哪个群/私聊点的赞。
        # **每个用户记多个会话**（群 + 私聊），结算时优先群聊：点赞是"半公开"的社交动作，
        # 在群里回一句比私聊更自然；只有该用户近期没有任何群会话时才退到私聊。
        self._recent_sessions: dict[tuple[str, str], dict[str, float]] = {}

        # ---- 请求中心运行时 ----
        self.request_center: Optional[RequestCenter] = None
        # bot 最近活跃的会话：sid → 时间戳（收消息/发消息都算）
        self._bot_active: dict[str, float] = {}
        # 请求回执台账：key → {"sid": 原始会话, "ts": 时间}
        self._request_receipts: dict[tuple, dict] = {}
        # 协议端类型缓存：adapter_name → (napcat/llonebot/snowluma/unknown, ts)
        self._protocol_cache: dict[str, tuple[str, float]] = {}
        # 轮询任务 & 事件处理任务（防止 create_task 被 GC）
        self._request_poll_task: Optional[asyncio.Task] = None
        self._request_tasks: set[asyncio.Task] = set()
        # 资料卡点赞增量轮询（SnowLuma 无点赞实时推送；原生推送到达后自动停用对应适配器）
        self.profile_like_poller = ProfileLikePoller()
        self._profile_like_poll_task: Optional[asyncio.Task] = None
        self._profile_like_wake_event: Optional[asyncio.Event] = None
        # request 钩子是否已装（按 adapter 名）
        self._request_hooks: dict[str, str] = {}

    async def initialize(self):
        """初始化运行时组件。

        支持多 QQ 适配器（多号部署）：维护 adapter_name → (adapter, self_id) 映射，
        事件处理时按 event.adapter.name / sid 动态取对应适配器，
        避免"用第一个号的身份处理第二个号的事件"。
        """
        # v1.3.3：poke_action_text 默认 false → true，对旧配置做一次性迁移
        self._migrate_poke_action_default()
        # 收集所有 QQ 适配器（按真实 AdapterManager API）
        self._adapters: dict[str, tuple] = {}   # adapter_name → (adapter, self_id)
        for ada, info in self._iter_qq_adapters():
            name = (
                getattr(info, "name", None)
                or getattr(ada, "name", None)
                or getattr(info, "adapter_id", None)
                or ""
            )
            if not name:
                continue
            cfg = (getattr(ada, "config", None)
                   or getattr(info, "config", None) or {})
            sid_self = self._extract_self_id(ada, info, cfg)
            self._adapters[name] = (ada, sid_self)

        if not self._adapters:
            # **不能 return**：适配器可能是"稍后才启用/新建"的（WebUI 里刚打开），
            # 早期 return 会让 store/locator 全部为 None →
            # 工具永远不进 tool_set（实机：用户明明开了「启用资料工具」，工具列表里却没有）。
            # 这里只告警，其余组件照常初始化，适配器按事件实时解析（晚绑定）。
            logger.warning(
                "[QQ增强2] 启动时未发现 QQ 适配器：工具与事件将按会话动态解析（晚绑定），"
                "适配器启用后无需重载插件。"
            )
        else:
            # 默认适配器（第一个）—— 用于无会话上下文时的兜底
            first_name = next(iter(self._adapters))
            self.adapter, self.self_id = self._adapters[first_name]
            if len(self._adapters) > 1:
                logger.info(f"[QQ增强2] 检测到 {len(self._adapters)} 个 QQ 适配器: {list(self._adapters)}")

        # 初始化组件（locator 支持多适配器：按 sid 动态取）
        data_dir = self.ctx.get_plugin_data_dir()
        self.store = EventStore(
            data_dir,
            max_events=self.perceive_max_events,
            window_seconds=self.perceive_window_seconds,
            ttl_hours=self.env_ttl_hours,
        )
        await self.store.start()
        await self.store.load_all()

        self.locator = MessageLocator(
            adapter=self.adapter,
            self_id=self.self_id,
            cache_size=8192,
            adapter_resolver=self._resolve_adapter,
        )

        self.wake_scheduler = WakeScheduler(
            ctx=self.ctx,
            adapter=self.adapter,
            self_id=self.self_id,
            message_locator=self.locator,
            wake_self_emoji=self.wake_self_emoji,
            wake_self_emoji_cooldown=self.wake_self_emoji_cooldown,
            wake_emoji_merge_seconds=self.wake_emoji_merge_seconds,
            wake_others_emoji=self.wake_others_emoji,
            wake_others_emoji_cooldown=self.wake_others_emoji_cooldown,
            wake_profile_like=self.wake_profile_like,
            wake_title=self.wake_title,
            wake_kicked=self.wake_kicked,
            profile_like_merge_window_seconds=self.profile_like_merge_window_seconds,
            wake_quiet_hours=self.wake_quiet_hours,
            wake_max_per_hour=self.wake_max_per_hour,
            wake_hint=self.wake_hint,
            self_id_resolver=self._resolve_self_id,
        )

        self.recall_rewriter = RecallRewriter(locator=self.locator)
        self.emoji_rewriter = EmojiRewriter()
        self.name_resolver = NameResolver(ttl=self.resolve_cache_seconds)

        # ---- 请求中心 ----
        if self.request_center is None:
            self.request_center = RequestCenter(data_dir)
            await self.request_center.start()
        if self._request_event_enabled():
            request_events.add_handler(self._on_raw_request)
            # 先给当前已存在的适配器装钩子；晚绑定的会在消息/工具注入时补装
            for _name, (_ada, _sid) in list(self._adapters.items()):
                self._ensure_request_hook(_name, getattr(_ada, "bot", None))
        # 用已有会话给"bot 最近活跃"做一次种子（不精确但比空好）
        await self._seed_bot_active()
        if self.request_poll_seconds > 0 and (
            self.request_group_join or self.request_group_invite
        ):
            # 重复 initialize（异常热重载）时不要起第二个轮询
            if self._request_poll_task is None or self._request_poll_task.done():
                self._request_poll_task = asyncio.create_task(
                    self._request_poll_loop()
                )

        if self.wake_profile_like and self.profile_like_poll_seconds > 0:
            # 重复 initialize（异常热重载）时不要起第二个轮询
            if (
                self._profile_like_poll_task is None
                or self._profile_like_poll_task.done()
            ):
                self._profile_like_wake_event = asyncio.Event()
                self._profile_like_poll_task = asyncio.create_task(
                    self._profile_like_poll_loop()
                )

        self._warn_if_no_vlm()
        logger.info("[QQ增强2] 初始化完成。")

    def _migrate_poke_action_default(self) -> None:
        """v1.3.3：把旧配置里的 `poke_action_text=false` 一次性改成 true。

        纯逻辑见 `qq_core.migrations`；这里负责取 data 目录和落盘回调。
        """
        try:
            changed = migrate_poke_action_default(
                self.plugin_cfg,
                self.ctx.get_plugin_data_dir(),
                self._save_plugin_config_key,
            )
            if changed:
                self.poke_action_text = True
                logger.info(
                    "[QQ增强2] 已迁移配置：poke_action_text 默认开启（一次性）"
                )
        except Exception as e:
            logger.warning(
                f"[QQ增强2] poke_action_text 迁移失败（将继续使用配置值）: "
                f"{type(e).__name__}: {e}"
            )
        # 以内存配置为准（用户手动关掉时 marker 已存在，不会强改）
        self.poke_action_text = bool(self.plugin_cfg.get("poke_action_text", True))

    def _save_plugin_config_key(self, key: str, value) -> None:
        """直接写插件配置文件（不触发 init_plugin 重载）。

        `ctx.plugin_mgr.update_plugin_config()` 会重新初始化插件，在
        initialize 里调用会造成递归/重载；这里按框架的存储格式直接落盘。
        """
        try:
            from core.plugin.manager import PLUGIN_CONFIG_DIR
        except Exception:
            return
        mgr = getattr(self.ctx, "plugin_mgr", None)
        plugin_id = ""
        for pid, inst in getattr(mgr, "plugin_instances", {}).items():
            if inst is self:
                plugin_id = pid
                break
        if not plugin_id:
            return
        path = Path(PLUGIN_CONFIG_DIR) / f"{plugin_id}.json"
        # 文件不存在时用内存配置兜底，避免只写一个 key 丢默认值
        data: dict = dict(self.plugin_cfg)
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                pass
        data[key] = value
        tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=4), encoding="utf-8")
        os.replace(tmp, path)
        try:
            mgr.plugin_configs.setdefault(plugin_id, {})[key] = value
        except Exception:
            pass

    def _warn_if_no_vlm(self) -> None:
        """启动时检查默认视觉模型：没配置就提前告警（否则用户只看到"头像没有描述"）。

        头像识别（qq_profile / 群头像）依赖 `models.default_vlm`；
        未配置时框架的 `get_default_vlm()` 会抛异常，旧版被静默吞掉。
        """
        if not getattr(self, "avatar_describe", True):
            return
        try:
            cfg = getattr(self.ctx, "config", None)
            getter = getattr(cfg, "get_config", None)
            ref = ""
            if callable(getter):
                ref = getter("models.default_vlm", "")
            elif isinstance(cfg, dict):
                ref = (cfg.get("models") or {}).get("default_vlm", "")
            if not ref:
                logger.warning(
                    "[QQ增强2] 未配置 models.default_vlm（默认视觉模型）："
                    "头像识别将只输出链接。请到 WebUI「模型」里设置默认视觉模型。"
                )
        except Exception:
            pass

    @staticmethod
    def _get_self_nickname(adapter) -> str:
        """取 bot 自己的昵称（框架在登录时缓存在 bot.self_nickname）。

        Args:
            adapter: 适配器实例。

        Returns:
            昵称；取不到返回空串。
        """
        bot = getattr(adapter, "bot", None)
        if bot is not None:
            nm = getattr(bot, "self_nickname", None)
            if nm:
                return str(nm).strip()
        return ""

    @staticmethod
    def _extract_self_id(ada, info, cfg) -> str:
        """提取适配器对应账号的 self_id（机器人自己的 QQ 号）。

        **框架 QQ 适配器的配置字段是 `bot_pid`，不是 `self_id`**
        （见 core/adapter/src/qq/schema.json + qq.py: `bt_uin=self.config["bot_pid"]`）。
        用错字段会拿到空串 → 所有"这是不是我自己"的判断全部失效
        （例如 bot 自己戳别人会被当成他人事件记录）。

        提取顺序：
        1. config["bot_pid"]（框架标准字段）★
        2. config["self_id"]（部分实现/旧配置）
        3. ada.bot.self_id（运行时由 bot.run() 设置）
        4. info.config 里的同名字段

        Args:
            ada: 适配器实例。
            info: AdapterInfo。
            cfg: 已取到的 config dict。

        Returns:
            self_id 字符串；都取不到时返回空串。
        """
        # 1/2. 从 config 取（bot_pid 优先）
        if isinstance(cfg, dict):
            for key in ("bot_pid", "self_id", "bot_uin", "uin"):
                v = cfg.get(key)
                if v:
                    return str(v)
        # 3. 运行时 bot 实例上的 self_id
        bot = getattr(ada, "bot", None)
        if bot is not None:
            v = getattr(bot, "self_id", None)
            if v:
                return str(v)
        # 4. info.config 兜底
        icfg = getattr(info, "config", None)
        if isinstance(icfg, dict):
            for key in ("bot_pid", "self_id"):
                v = icfg.get(key)
                if v:
                    return str(v)
        return ""

    async def _add_env_event(self, ev, self_id: str) -> bool:
        """把事件加入群动态存储（**只收"其他用户之间"的事件**）。

        群动态的语义是"群里其他人之间发生了什么"。凡是涉及 bot 自己的事件
        （别人戳 bot / bot 禁言别人 / 自己的群名片被改 / 别人撤回 bot 的消息……）
        都不进摘要：
          · 其中大部分由专门通道处理（唤醒、框架原生 [Poke] 文本、QQ增强1 禁言提醒）；
          · 剩下的写进摘要只会污染上下文、让模型误以为"有人在对我做某事"。

        Args:
            ev: 归一化后的事件。
            self_id: 机器人自己的 QQ 号。

        Returns:
            True = 已入 store；False = 因涉及自己而跳过。
        """
        # 自己的禁言操作（self_action）是显式允许的"与自己有关"事件
        if involves_self(ev, self_id) and not ev.extra.get("self_action"):
            if self.debug_log:
                logger.info(
                    f"[QQ增强2] 跳过与 bot 相关的事件（不进群动态）: "
                    f"{ev.etype} actor={ev.actor} target={ev.target}"
                )
            return False
        await self.store.add(ev)
        return True

    def _env_etypes(self) -> set:
        """环境摘要要渲染的事件类型。

        注意：**撤回（E_RECALL）默认不进摘要** —— 被撤回的原文已经通过
        `recall_rewriter` 在原消息下追加了 `[已撤回｜...]` 标注，摘要里再写
        一遍"X 撤回了一条消息"是重复的无效信息（且会挤占摘要预算）。
        如需保留，打开 `recall_in_env`。

        Returns:
            事件类型集合。
        """
        # 退群/被踢不进摘要（改走 notice 唤醒，对齐 QQ增强1 的入群感知）
        types = {E_POKE, E_EMOJI_LIKE, E_TITLE, E_CARD, E_ADMIN}
        if self.collect_group_ban or self.collect_self_ban:
            types.add(E_BAN)
        # 解禁：自己开了禁言/解禁任一项都要取（配对用），是否单独成行看 show_self_unban
        if self.collect_group_ban or self.collect_self_ban or self.collect_self_unban:
            types.add(E_UNBAN)
        if self.recall_in_env:
            types.add(E_RECALL)
        return types

    def _iter_qq_adapters(self):
        """遍历已启动的 QQ 适配器，产出 (adapter_instance, info)。

        **真实 AdapterManager 没有 `get_all_adapters()`**（3.1.2 / 3.2.0 实测）：
          · `get_adapters()`      → dict[str, BaseAdapter]（已启动的实例）★首选
          · `get_adapters_info()` → list[AdapterInfo]（含未启用的，来自配置）
          · `get_adapter(name)`   → BaseAdapter | None
          · `get_adapter_infos()` → get_adapters_info 的 deprecated 别名

        多路径兼容（首选最直接的）：
        1. get_adapters() → dict
        2. get_adapters_info() / get_adapter_infos() + get_adapter(name)
        3. get_all_adapters()（旧实现 / 测试替身）
        4. 内部 _adapters dict（最后手段）

        Yields:
            (adapter, info) 元组，只含平台为 QQ 的。
        """
        mgr = getattr(self.ctx, "adapter_mgr", None)
        if mgr is None:
            return

        def _is_qq(ada, info) -> bool:
            platform = (getattr(info, "platform", None)
                        or getattr(ada, "platform", None) or "")
            return str(platform).upper() == "QQ"

        # 路径 1：get_adapters() → dict[str, adapter]（最直接）
        fn_dict = getattr(mgr, "get_adapters", None)
        if callable(fn_dict):
            try:
                mapping = fn_dict()
                if isinstance(mapping, dict):
                    for ada in mapping.values():
                        info = getattr(ada, "info", None)
                        if _is_qq(ada, info):
                            yield ada, info
                    return
            except Exception:
                pass

        # 路径 2：info 列表 + get_adapter(name)
        infos = None
        for getter in ("get_adapters_info", "get_adapter_infos"):
            fn = getattr(mgr, getter, None)
            if callable(fn):
                try:
                    infos = fn()
                    if isinstance(infos, list):
                        break
                except Exception:
                    infos = None
        if isinstance(infos, list):
            get_one = getattr(mgr, "get_adapter", None)
            for info in infos:
                if str(getattr(info, "platform", None) or "").upper() != "QQ":
                    continue
                if not bool(getattr(info, "enabled", True)):
                    continue
                inst = None
                if callable(get_one):
                    try:
                        inst = get_one(
                            getattr(info, "name", "") or getattr(info, "adapter_id", "")
                        )
                    except Exception:
                        inst = None
                if inst is not None:
                    yield inst, info
            return

        # 路径 3：旧实现 / 测试替身
        get_all = getattr(mgr, "get_all_adapters", None)
        if callable(get_all):
            try:
                for ada in get_all() or []:
                    info = getattr(ada, "info", None)
                    if _is_qq(ada, info):
                        yield ada, info
                return
            except Exception:
                pass

        # 路径 4：内部 dict
        raw = getattr(mgr, "_adapters", None)
        if isinstance(raw, dict):
            for ada in raw.values():
                info = getattr(ada, "info", None)
                if _is_qq(ada, info):
                    yield ada, info

    def _resolve_adapter(self, adapter_name: str):
        """按适配器名取 (adapter, self_id)；**优先取框架当前实例**。

        适配器在 WebUI 里重启/改配置后会被重建（旧实例已关闭、websocket=None），
        缓存的实例会让工具报 `NapCat WebSocket 未连接`。实现见
        `qq_core/adapter_bind.py`（纯逻辑，可单测）。

        Args:
            adapter_name: 适配器名（sid 的第一段 / event.adapter.name）。

        Returns:
            (adapter, self_id) 元组。
        """
        if not isinstance(getattr(self, "_adapters", None), dict):
            self._adapters = {}

        def _self_id_of(ada) -> str:
            return self._extract_self_id(
                ada, getattr(ada, "info", None), getattr(ada, "config", None) or {},
            )

        return resolve_adapter(
            self.ctx,
            adapter_name,
            self._adapters,
            getattr(self, "adapter", None),
            getattr(self, "self_id", ""),
            _self_id_of,
        )

    def _refresh_adapters(self) -> None:
        """把框架当前的 QQ 适配器同步进 `_adapters`。

        WebUI 里新启用适配器 / 重启适配器（新实例）时，只靠 initialize 的
        快照会漏掉新号；轮询与事件路径都先刷新一次（成本≈遍历一个小 dict）。
        """
        found: dict[str, tuple] = {}
        for ada, info in self._iter_qq_adapters():
            name = (
                getattr(info, "name", None)
                or getattr(ada, "name", None)
                or getattr(info, "adapter_id", None)
                or ""
            )
            if not name:
                continue
            cfg = (getattr(ada, "config", None)
                   or getattr(info, "config", None) or {})
            found[name] = (ada, self._extract_self_id(ada, info, cfg))
        if found:
            self._adapters.update(found)

    def _resolve_self_id(self, adapter_name: str) -> str:
        """按适配器名取该号的 self_id（多号部署必需）。

        Args:
            adapter_name: 适配器名。

        Returns:
            self_id 字符串；找不到时回退默认。
        """
        return self._resolve_adapter(adapter_name)[1]

    def _remember_session(self, adapter_name: str, uid: str, sid: str,
                          *, spoke: bool = False) -> None:
        """记录"某用户最近活跃的会话"（供没有 group_id 的事件兜底）。

        每个用户保留**多个**会话（群 + 私聊各记各的，最多 8 个），
        `_resolve_like_sid` 再按"最后活跃的会话"挑（群/私聊一起比）。
        实现见 `qq_core/session_pick.py`（纯逻辑，可单测）。

        Args:
            adapter_name: 适配器名。
            uid: 用户 QQ。
            sid: 会话 ID（不能是 None 会话）。
        """
        remember_session(self._recent_sessions, adapter_name, uid, sid, spoke=spoke)

    def _resolve_like_sid(self, adapter_name: str, raw: dict, operator: str) -> str:
        """给"资料卡被赞"选一个真实存在的会话。

        profile_like 的 notice **没有 group_id**，框架会按 `user_id` 建会话，
        而该字段是空的 → `qq:dm:None`。必须自己挑：

        1. 协议端给了 group_id（部分实现会带）→ 用那个群；
        2. 否则用"这个用户**最后活跃**的会话"（7 天内，群聊/私聊一起比，
           优先取该用户真发过言的会话）；
        3. 都没有 → 用和他的私聊 `adapter:dm:uid`（即使当前不存在，也可能可发送）。

        Args:
            adapter_name: 适配器名。
            raw: 原始 notice。
            operator: 点赞的人 QQ。

        Returns:
            会话 ID。
        """
        gid = str((raw or {}).get("group_id") or "")
        if gid and gid != "None":
            return f"{adapter_name}:gm:{gid}"
        return pick_like_sid(
            self._recent_sessions,
            adapter_name,
            operator,
            force_dm=self.profile_like_dm_only,
        )

    def _message_in_buffer(self, sid: str, message_id: str) -> bool:
        """判断某条消息是否还在会话缓冲区里（= 会和本次唤醒同一批送给 LLM）。

        只读 `SessionBuffer.buffer` 的列表，**不加锁、不 await**：
        检查长度很小（前文上限一般 5 条），不会阻塞事件循环；
        列表快照用 list() 复制，避免并发修改导致的迭代异常。

        Args:
            sid: 会话 ID。
            message_id: 消息 ID（空=直接 False）。

        Returns:
            True = 还在缓冲区。
        """
        mid = str(message_id or "")
        if not mid:
            return False
        try:
            buf = self.ctx.get_buffer(sid)
            events = list(getattr(buf, "buffer", None) or [])
        except Exception:
            return False
        for ev in events:
            msg = getattr(ev, "message", None)
            if str(getattr(msg, "message_id", "") or "") == mid:
                return True
        return False

    def _self_id_for_event(self, adapter_name: str, event=None) -> str:
        """取当前事件所属账号的 self_id（三级兜底 + 自学习）。

        优先级：
        1. 注册表（initialize 时从 config.bot_pid 提取）
        2. **事件自带的 self_id** —— 框架每条 KiraIMMessage 都填了
           （core/adapter/src/qq/im.py 里 `self_id=str(self_id)`），最可靠。
           注册表因配置字段差异为空时靠这一步兜底：空 self_id 会导致
           · get_stranger_info(user_id="") 挂满 10 秒超时
           · "是否自己"判断全部失效（别人戳 bot 被当他人事件、bot 禁言被当他人禁言）
        3. adapter.bot.self_id（运行时由 bot.run() 设置）

        学到后写回注册表，后续事件零成本。

        Args:
            adapter_name: 适配器名（sid 第一段）。
            event: KiraMessageEvent（可选，用于读 message.self_id）。

        Returns:
            self_id 字符串（可能为空）。
        """
        cur = self._resolve_self_id(adapter_name)
        if cur:
            return str(cur)

        learned = ""
        msg = getattr(event, "message", None) if event is not None else None
        for cand in (
            getattr(msg, "self_id", "") if msg is not None else "",
            # KiraMessageBatchEvent 直接暴露 self_id 属性（= messages[-1].self_id）
            getattr(event, "self_id", "") if event is not None else "",
            getattr(getattr(self._resolve_adapter(adapter_name)[0], "bot", None), "self_id", ""),
        ):
            if cand:
                learned = str(cand)
                break

        if learned:
            # 写回注册表（adapter 实例保持不变）
            try:
                ada = self._adapters.get(adapter_name)
                if ada:
                    self._adapters[adapter_name] = (ada[0], learned)
                else:
                    self._adapters[adapter_name] = (
                        self._resolve_adapter(adapter_name)[0], learned)
            except Exception:
                pass
            logger.info(f"[QQ增强2] 自学习到 {adapter_name} 的 self_id={learned}")
        return learned

    async def terminate(self):
        """清理资源。"""
        if self.wake_scheduler:
            try:
                await self.wake_scheduler.terminate()
            except Exception as e:
                logger.debug(f"[QQ增强2] 唤醒调度器清理异常: {e}")
        if self.store:
            await self.store.stop()
        # 清空贴表情/撤回归档（模块级全局状态）
        if self.emoji_rewriter:
            self.emoji_rewriter.clear()
        if self.name_resolver:
            self.name_resolver.clear()
        # 资料卡点赞轮询：先停任务并清内存状态
        if self._profile_like_poll_task:
            self._profile_like_poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._profile_like_poll_task
            self._profile_like_poll_task = None
        self._profile_like_wake_event = None
        if self.profile_like_poller:
            self.profile_like_poller.clear()
        # 请求中心：先停轮询，再反注册事件处理器、落盘
        if self._request_poll_task:
            self._request_poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._request_poll_task
            self._request_poll_task = None
        for task in list(self._request_tasks):
            task.cancel()
        self._request_tasks.clear()
        request_events.remove_handler(self._on_raw_request)
        if not request_events.has_handlers():
            request_events.uninstall()
        if self.request_center:
            await self.request_center.stop()
        logger.info("[QQ增强2] 已停止。")

    # ==================== 感知层：im_message 收集他人事件 ====================

    # 优先级选择：用 LOW（-50）而非 HIGH。
    # 原因：S/Z/anti-harass/QQ增强1 都在 HIGH(50) 或更高，
    # 同优先级时执行顺序取决于插件加载顺序（不稳定）。
    # 我们用 LOW 保证在它们之后执行，避免顺序不确定带来的行为差异。
    # （框架对 notice 事件的 discard/trigger 只设策略不中断，所有 handler 都会跑完，
    #   所以后执行是安全的。）
    @on.im_message(priority=Priority.LOW)
    async def on_im_message(self, event: KiraMessageEvent, *_):
        """感知 notice 事件（他人事件 → store；唤醒级事件 → trigger）。"""
        if not self.store or not self.wake_scheduler:
            return

        # 只处理 QQ 平台
        if str(getattr(event.adapter, "platform", "")).upper() != "QQ":
            return

        # 晚绑定适配器：每条消息都幂等地确认一次 request 钩子（命中即返回，成本≈0）
        try:
            _an_hook = str(getattr(event.adapter, "name", "") or "")
            if _an_hook:
                self._notify_profile_like_adapter_activity(_an_hook)
            if _an_hook and self._request_event_enabled():
                _ada_hook, _ = self._resolve_adapter(_an_hook)
                self._ensure_request_hook(_an_hook, getattr(_ada_hook, "bot", None))
        except Exception:
            pass

        # 未来框架可能把 request 作为普通/notice 事件投递（我们提的 PR 形状）：
        # 与补丁路径统一走 request_center，按 flag 去重，不会重复通知。
        _raw_any = getattr(event.message, "raw_message", None)
        if isinstance(_raw_any, dict) and _raw_any.get("post_type") == "request":
            self._schedule_request_event(
                _raw_any,
                getattr(self._resolve_adapter(
                    str(getattr(event.adapter, "name", "") or ""))[0], "bot", None),
            )
            return

        # 只处理 notice 事件
        if not event.is_notice:
            # 记录"bot 最近活跃的会话"（请求通知兜底用）
            try:
                _sid_b = getattr(event.session, "sid", "") or ""
                if _sid_b:
                    self._bot_active[_sid_b] = time.time()
            except Exception:
                pass
            # 记录"谁最近在哪个会话活跃"（profile_like 兜底用）
            try:
                _sid0 = getattr(event.session, "sid", "") or ""
                _an0 = _sid0.split(":", 1)[0] if ":" in _sid0 else ""
                sender0 = getattr(event.message, "sender", None)
                uid0 = str(getattr(sender0, "user_id", "") or "")
                self._remember_session(_an0, uid0, _sid0, spoke=True)
            except Exception:
                pass
            # 顺便缓存群名（普通消息也带 group_name，成本 0）
            grp0 = getattr(event.message, "group", None)
            if self.wake_scheduler and grp0 is not None:
                self.wake_scheduler.remember_group_name(
                    str(getattr(grp0, "group_id", "") or ""),
                    getattr(grp0, "group_name", ""))
            # 记录普通消息到 locator（用于撤回定位）
            if event.message.message_id and event.message.chain:
                msg_text = " ".join(ele.repr for ele in event.message.chain)
                await self.locator.record_incoming(
                    message_id=event.message.message_id,
                    sender=str(event.message.sender.user_id) if event.message.sender else "",
                    sender_name=str(event.message.sender.nickname) if event.message.sender else "",
                    text=msg_text,
                    is_self=(str(event.message.self_id) == str(event.message.sender.user_id) if event.message.sender else False),
                )
            return

        # 归一化 notice 事件
        raw = event.message.raw_message
        if not isinstance(raw, dict):
            return

        # 请求回执：好友通过 / 入群（好友申请被拒、群申请被拒 QQ 不发事件）
        if raw.get("notice_type") in ("friend_add", "group_increase"):
            _an_out = str(getattr(event.adapter, "name", "") or "")
            if not _an_out and ":" in (getattr(event.session, "sid", "") or ""):
                _an_out = event.session.sid.split(":", 1)[0]
            try:
                await self._handle_request_outcome(raw, _an_out)
            except Exception as e:
                logger.debug(f"[QQ增强2] 请求回执处理失败: {type(e).__name__}: {e}")
            # 继续走原有 notice 归一化（friend_add 目前 normalizer 不认识，会返回 None）

        group_id = str(raw.get("group_id") or "")
        raw_sid = str(getattr(event.session, "sid", "") or "")
        adapter_name = (
            (raw_sid.split(":", 1)[0] if ":" in raw_sid else "")
            or str(getattr(getattr(event, "adapter", None), "name", "") or "")
        )
        sid = raw_sid or (
            f"{adapter_name}:gm:{group_id}" if group_id else f"{adapter_name}:dm:"
        )

        # 记住群名：唤醒事件是我们自己构造的 KiraMessageEvent，框架不会帮查群名，
        # 不缓存的话 LLM 每轮看到 `[group_name: None group_id: 188395693 ...]`。
        if self.wake_scheduler and group_id:
            grp = getattr(event.message, "group", None)
            if grp is not None:
                self.wake_scheduler.remember_group_name(
                    group_id, getattr(grp, "group_name", ""))

        # 多号部署：按事件所属适配器取该号的 self_id
        # （否则会用第一个号的身份判断"是否自己"，导致 group_ban/poke 误判）
        cur_self_id = self._self_id_for_event(adapter_name, event)

        qq_event = normalize_notice(
            raw,
            sid=sid,
            self_id=cur_self_id,
            group_id=group_id,
            collect_self_ban=self.collect_self_ban,
            collect_self_unban=self.collect_self_unban,
        )
        if not qq_event:
            return

        # 补昵称：框架的 notice 事件只填了 sender.nickname（= actor），
        # **target 的昵称根本没查**（所以会出现"用户769690776(周武) 戳了戳 用户1593462500"）。
        # 这里两层补全：① 先吃框架已查到的 actor 昵称（零成本）
        #              ② 缺的（尤其 target）走 NameResolver（带缓存）
        try:
            sender = getattr(event.message, "sender", None)
            if sender and str(getattr(sender, "user_id", "")) == qq_event.actor:
                nm = str(getattr(sender, "nickname", "") or "").strip()
                if nm and nm != "None":
                    qq_event.actor_name = nm
            if not qq_event.actor_name:
                # 兜底：从 raw_message 里找（部分协议端带 nickname 字段）
                for k in ("nickname", "card", "operator_nick", "sender_nick"):
                    v = raw.get(k)
                    if v:
                        qq_event.actor_name = str(v)
                        break

            # 走 resolver 补 actor / target 的昵称（内部有缓存，命中零成本）
            if self.name_resolver and self.resolve_nickname:
                cur_adapter, _ = self._resolve_adapter(adapter_name)
                gid_for_name = group_id or ""
                if qq_event.actor and not qq_event.actor_name:
                    qq_event.actor_name = await self.name_resolver.resolve(
                        cur_adapter, adapter_name, gid_for_name, qq_event.actor,
                    )
                if qq_event.target and not qq_event.target_name:
                    # 目标是自己时用 bot 自己的昵称（省一次查询）
                    if cur_self_id and str(qq_event.target) == str(cur_self_id):
                        qq_event.target_name = self._get_self_nickname(cur_adapter)
                    if not qq_event.target_name:
                        qq_event.target_name = await self.name_resolver.resolve(
                            cur_adapter, adapter_name, gid_for_name, qq_event.target,
                        )
        except Exception as e:
            logger.debug(f"[QQ增强2] 补昵称失败: {type(e).__name__}: {e}")

        # 记录"这个用户最近在哪个会话活跃"（profile_like 兜底用）
        if qq_event.actor:
            self._remember_session(adapter_name, qq_event.actor, sid)

        # 按类型过滤
        if qq_event.etype == E_POKE and not self.collect_poke:
            return
        if qq_event.etype == E_EMOJI_LIKE and not self.collect_emoji_like:
            return
        if qq_event.etype in (E_BAN, E_UNBAN):
            # 自己的操作与"他人被禁言"是两个独立开关；自己的禁言/解禁再各自独立
            if qq_event.extra.get("self_action"):
                if qq_event.etype == E_BAN:
                    if not self.collect_self_ban:
                        return
                elif not (self.collect_self_ban or self.collect_self_unban):
                    # 解禁事件即使不展示也要收（给禁言条目配对"（已解除）"）
                    return
            elif not self.collect_group_ban:
                return
        if qq_event.etype == E_RECALL and not self.collect_recall:
            return
        if qq_event.etype == E_MEMBER_DECREASE and not self.collect_member_decrease:
            return
        if qq_event.etype == E_TITLE and not self.collect_title:
            return
        if qq_event.etype in (E_CARD, E_ADMIN) and not self.collect_card_admin:
            return

        # 唤醒级事件处理
        if qq_event.etype == E_PROFILE_LIKE_SELF:
            await self._dispatch_profile_like(
                adapter_name,
                qq_event,
                raw=raw,
                framework_sid=sid,
                source="push",
            )
            return

        if qq_event.etype == E_KICKED_SELF:
            if self.wake_kicked:
                await self.wake_scheduler.trigger_kicked_self(qq_event)
            return

        if qq_event.etype == E_TITLE_SELF:
            if self.wake_title:
                await self.wake_scheduler.trigger_title_self(qq_event)
            return

        if qq_event.etype == E_EMOJI_LIKE:
            # 贴表情：判断是给自己还是他人（与 wake_self_emoji 开关解耦——判定必须准确）
            # 注意：lookup 只做一次，避免 _is_self_message 内外重复查询
            msg_id = qq_event.extra.get("message_id", "")
            info = await self.locator.lookup(msg_id, qq_event.sid) if msg_id else None
            is_self_msg = bool(info.get("is_self", False)) if info else False
            msg_author = info.get("sender", "") if info else ""
            msg_author_name = info.get("sender_name", "") if info else ""
            msg_excerpt = info.get("text", "")[:20] if info else ""

            if is_self_msg:
                # 给自己贴 → 立即唤醒（受 wake_self_emoji 开关控制）
                if self.wake_self_emoji:
                    await self.wake_scheduler.trigger_emoji_like_self(qq_event, msg_author, msg_author_name, msg_excerpt)
                else:
                    # 开关关闭：不唤醒，但也不能当成"他人贴"归档（自己的消息无需原文标注）
                    pass
            elif info is None:
                # 消息作者查不到（重启后 L1 空、get_msg 超时/被限流）：
                # **无法确认这条消息是不是 bot 自己的** —— 不能当成"他人事件"，
                # 否则"别人给 bot 的旧消息贴表情"会漏进群动态（作者显示成"用户(未知)"）。
                # 归档/唤醒也依赖作者信息，一律跳过，只留调试日志。
                if self.debug_log:
                    logger.info(
                        f"[QQ增强2] 跳过作者未知的贴表情事件: "
                        f"sid={sid} message_id={msg_id} actor={qq_event.actor}"
                    )
            else:
                # 他人贴 → 归档到贴表情存储（用于原文标注）
                if self.emoji_rewriter:
                    self.emoji_rewriter.archive(
                        sid=qq_event.sid,
                        message_id=msg_id,
                        message_text=info.get("text", "") if info else "",
                        emoji_ids=qq_event.extra.get("emoji_ids", []),
                        count=qq_event.extra.get("count", 1),
                        operator=qq_event.actor,
                        operator_name=qq_event.actor_name,
                        ts=qq_event.ts,
                    )
                # 他人贴表情 → 唤醒（合并窗口 + 冷却都在调度器内部处理）
                if self.wake_others_emoji:
                    # 被贴的消息是否还在会话缓冲区？
                    # 在 → 它会被同批次一起送给 LLM（自带 ↑ 标注）→ 唤醒正文不再复述事实
                    # 不在 → 事实是唯一信息来源，照常写
                    await self.wake_scheduler.trigger_others_emoji_like(
                        qq_event, msg_author, msg_author_name, msg_excerpt,
                        in_buffer=self._message_in_buffer(sid, msg_id),
                    )
                elif self.collect_emoji_like_env:
                    # 不唤醒 → 入 store（群动态摘要可见）
                    # 默认关闭：贴表情已由"自己被贴唤醒 / 他人贴表情可唤醒"两路推送覆盖，
                    # 再默认进群动态摘要会重复且浪费 token
                    await self._add_env_event(qq_event, cur_self_id)
            return

        # 撤回事件：归档
        if qq_event.etype == E_RECALL:
            msg_id = qq_event.extra.get("message_id", "")
            if msg_id:
                info = await self.locator.lookup(msg_id, qq_event.sid)
                # 私聊撤回：notice 里的 user_id 是会话对端，不是操作者。
                # 只有台账能告诉我们"被撤回的是谁的消息"：
                #   · is_self=True → bot 自己撤回的 → 自己动作，不进群动态
                #   · 否则 → 把作者补成 target，摘要才不会张冠李戴
                if not qq_event.extra.get("is_group") and info:
                    if info.get("is_self"):
                        if self.debug_log:
                            logger.info(
                                f"[QQ增强2] 跳过 bot 自己的撤回: {qq_event.sid} "
                                f"message_id={msg_id}"
                            )
                        return
                    qq_event.target = str(info.get("sender") or "")
                    qq_event.target_name = str(info.get("sender_name") or "")
                if info:
                    await self.locator.archive_recall(
                        sid=qq_event.sid,
                        message_id=msg_id,
                        sender=info.get("sender", ""),
                        sender_name=info.get("sender_name", ""),
                        text=info.get("text", ""),
                        ts=qq_event.ts,
                        operator=qq_event.actor,
                        operator_name=qq_event.actor_name,
                        sub_type=qq_event.extra.get("sub_type", ""),
                        is_group=qq_event.extra.get("is_group", False),
                    )
            # 撤回归档后也入 store（环境摘要可见；涉及 bot 自己的不进）
            if self.debug_log:
                logger.info(
                    f"[QQ增强2] 收集事件 {sid}: recall "
                    f"actor={qq_event.actor} target={qq_event.target}"
                )
            await self._add_env_event(qq_event, cur_self_id)
            return

        # 退群/被踢：不进摘要，改成 notice（和 QQ增强1 的入群感知同款）
        if qq_event.etype == E_MEMBER_DECREASE:
            if self.wake_member_decrease:
                await self.wake_scheduler.trigger_member_decrease(qq_event)
            return

        # 其他事件：入 store（涉及 bot 自己的不进群动态）
        if self.debug_log:
            logger.info(
                f"[QQ增强2] 收集事件 {sid}: {qq_event.etype} "
                f"actor={qq_event.actor} target={qq_event.target} "
                f"extra={qq_event.extra}"
            )
        await self._add_env_event(qq_event, cur_self_id)

    # ==================== 环境注入：llm_request 阶段 ====================

    @on.llm_request(priority=Priority.LOW)
    async def on_llm_request(self, event: KiraMessageBatchEvent, req: LLMRequest, *_):
        """注入环境摘要 + 撤回/贴表情改写。

        注意：环境摘要受 env_inject_min_interval 节流，但撤回/贴表情改写
        必须每轮执行（否则标注会丢失），两者解耦。
        """
        if not self.store or not self.recall_rewriter:
            return

        sid = event.sid

        # 环境摘要注入（可节流）
        should_inject = True
        if self.env_inject_min_interval > 0:
            last = self._last_env_inject.get(sid, 0)
            if time.time() - last < self.env_inject_min_interval:
                should_inject = False

        if should_inject:
            now_ts = time.time()
            # 查询下限取三者最大值：全局窗口只作安全阀，真正的显示由分类型新鲜期决定
            lookback = max(self.perceive_window_seconds,
                           self.env_fresh_seconds, self.env_slow_seconds)
            events = await self.store.get_events(
                sid,
                since_ts=now_ts - lookback,
                etypes=self._env_etypes(),
            )
            # 禁言补报标记的容量保护（按 eid 记录，只增不减）
            self._ban_expiry_announced = prune_expiry_announced(
                self._ban_expiry_announced, now_ts)
            # 分类型新鲜期 + 禁言状态机（到期只补报一次）
            events = filter_env_events(
                events,
                now=now_ts,
                fresh_seconds=self.env_fresh_seconds,
                slow_seconds=self.env_slow_seconds,
                expiry_announced=self._ban_expiry_announced,
            )
            # 历史残留兜底：旧版本落盘/内存里可能还有"涉及 bot 自己"的事件
            # （例如别人戳 bot），渲染前按当前 self_id 再过滤一次。
            adapter_name_env = sid.split(":", 1)[0] if ":" in sid else ""
            cur_self_id_env = self._self_id_for_event(adapter_name_env, event)
            if cur_self_id_env:
                events = [
                    e for e in events
                    if not involves_self(e, cur_self_id_env) or e.extra.get("self_action")
                ]
            env_text = render_env_summary(
                events,
                max_per_type=self.perceive_max_per_type,
                max_chars=self.env_max_chars,
                poke_action_text=self.poke_action_text,
                show_time=self.env_show_time,
                now=now_ts,
                expiry_announced=self._ban_expiry_announced,
                # 私聊不写"群动态"：会话里只有用户和 bot 两方
                is_group=(":gm:" in sid),
                show_self_unban=self.collect_self_unban,
            )
            if env_text:
                # 插入到 user_prompt 最前（persist=False，不污染历史）
                req.user_prompt.insert(0, Prompt(env_text, name="qq_social_env", persist=False))
                self._last_env_inject[sid] = time.time()
                # 框架日志只打印 persist=True 的 Prompt（避免刷屏），
                # 所以环境块默认不出现在 cmd 日志里。debug_log 开启时单独打一条，
                # 方便确认功能是否生效。
                if self.debug_log:
                    logger.info(f"[QQ增强2] 注入动态 {sid}: {env_text}")

        # 撤回改写（每轮执行，不受节流影响）
        await self.recall_rewriter.rewrite(
            sid=sid,
            req=req,
            recall_rewrite=self.recall_rewrite,
            recall_show_content=self.recall_show_content,
        )

        # 贴表情标注改写（每轮执行，不受节流影响）
        if self.emoji_rewriter:
            await self.emoji_rewriter.rewrite(
                sid=sid,
                req=req,
                enabled=self.collect_emoji_like,
            )

    # ==================== 请求中心：好友申请 / 加群 / 群邀请 ====================

    @property
    def auto_handle(self) -> bool:
        """qq_request 工具读取：是否允许 AI 自主改状态。"""
        return bool(self.request_auto_handle)

    @property
    def ask_owner_enabled(self) -> bool:
        """qq_request 工具读取：是否允许 ask_owner。"""
        return bool(self.request_ask_owner)

    def kind_enabled(self, kind: str) -> bool:
        """某类请求/关系操作是否开启（工具与事件共用）。"""
        if kind == KIND_FRIEND:
            return bool(self.request_friend)
        if kind == KIND_GROUP_JOIN:
            return bool(self.request_group_join)
        if kind == KIND_GROUP_INVITE:
            return bool(self.request_group_invite)
        if kind == "delete_friend":
            return bool(self.delete_friend_enabled)
        if kind == "leave_group":
            return bool(self.leave_group_enabled)
        return False

    def _request_event_enabled(self) -> bool:
        """是否需要 request 事件通道（只有申请类开关才需要）。"""
        return bool(
            self.request_friend or self.request_group_join or self.request_group_invite
        )

    def _request_tool_active(self) -> bool:
        """qq_request 是否注入：总开关 + 至少一个具体能力开启。"""
        if not self.tools_request:
            return False
        return any(self.kind_enabled(k) for k in (
            KIND_FRIEND, KIND_GROUP_JOIN, KIND_GROUP_INVITE,
            "delete_friend", "leave_group",
        ))

    def _self_id_for_adapter(self, adapter_name: str) -> str:
        entry = self._adapters.get(adapter_name)
        if entry:
            return str(entry[1] or "")
        try:
            adapter, sid = self._resolve_adapter(adapter_name)
            return str(sid or getattr(adapter, "self_id", "") or "")
        except Exception:
            return ""

    # ---------- 事件入口 ----------

    async def _on_raw_request(self, data: dict, client) -> None:
        """request_events 的处理器：立刻返回，重活交给后台任务。"""
        self._schedule_request_event(data, client)

    def _schedule_request_event(self, data: dict, client) -> None:
        try:
            task = asyncio.create_task(self._process_request_event(data, client))
        except RuntimeError:  # 事件循环已关闭（卸载中）
            return
        self._request_tasks.add(task)
        task.add_done_callback(self._on_request_task_done)

    def _on_request_task_done(self, task: asyncio.Task) -> None:
        """回收后台任务：移除引用并记录未处理异常（避免静默 Task exception）。"""
        self._request_tasks.discard(task)
        if task.cancelled():
            return
        try:
            exc = task.exception()
        except Exception:
            return
        if exc is not None:
            logger.error(f"[QQ增强2] 处理 request 事件异常: {type(exc).__name__}: {exc}")

    def _ensure_request_hook(self, adapter_name: str, client) -> str:
        """幂等地给客户端装 request 钩子（原生优先，补丁兜底）。"""
        if client is None:
            return "none"
        status = request_events.ensure_hook(client)
        prev = self._request_hooks.get(adapter_name)
        if status != prev and status not in ("none",):
            logger.info(
                f"[QQ增强2] request 事件通道（{adapter_name}）: {status}"
            )
        self._request_hooks[adapter_name] = status
        return status

    async def _process_request_event(self, data: dict, client) -> None:
        """归一化 request 事件 → 入库 → 通知。"""
        if not self.request_center or not isinstance(data, dict):
            return
        if data.get("post_type") != "request":
            return

        self_id = str(data.get("self_id") or "") or str(
            getattr(client, "self_id", "") or ""
        )
        adapter_name = ""
        for name, (_ada, sid_self) in list(self._adapters.items()):
            if self_id and str(sid_self) == self_id:
                adapter_name = name
                break
        if not adapter_name:
            # 单号部署 / self_id 还没学到：按客户端实例反查
            for name, (ada, sid_self) in list(self._adapters.items()):
                if getattr(ada, "bot", None) is client:
                    adapter_name = name
                    self_id = str(sid_self or self_id)
                    break
        if not adapter_name and len(self._adapters) == 1:
            adapter_name = next(iter(self._adapters))
            self_id = str(self._adapters[adapter_name][1] or self_id)
        if not adapter_name:
            logger.debug(f"[QQ增强2] 无法定位 request 事件的适配器: self_id={self_id}")
            return

        reqs = normalize_event(data, adapter_name, self_id)
        reqs = [r for r in reqs if self.kind_enabled(r.kind)]
        fresh = self.request_center.ingest(reqs)
        for req in fresh:
            await self._fill_request_names(req, adapter_name)
            await self._announce_request(req)

    async def _fill_request_names(self, req, adapter_name: str) -> None:
        """补昵称/群名（有缓存，缺了才查）。"""
        adapter, _ = self._resolve_adapter(adapter_name)
        if adapter is None:
            return
        if req.user_id and not req.user_name and self.name_resolver:
            try:
                req.user_name = await self.name_resolver.resolve(
                    adapter, adapter_name, req.group_id, req.user_id,
                )
            except Exception:
                pass
        if (req.inviter_id and req.inviter_id != req.user_id
                and not req.inviter_name and self.name_resolver):
            try:
                req.inviter_name = await self.name_resolver.resolve(
                    adapter, adapter_name, req.group_id, req.inviter_id,
                )
            except Exception:
                pass
        if req.group_id and not req.group_name and self.wake_scheduler:
            try:
                req.group_name = await self.wake_scheduler._get_group_name(
                    adapter_name, req.group_id,
                )
            except Exception:
                pass

    async def _announce_request(self, req) -> None:
        """按路由规则把请求通知送进某个会话（notice 事件，走统一唤醒收口）。"""
        if not self.kind_enabled(req.kind) or not self.wake_scheduler:
            return
        sid = self._pick_request_sid_for(req)
        if not sid:
            logger.debug(
                f"[QQ增强2] 请求通知没有可用会话: {req.kind} "
                f"adapter={req.adapter} group={req.group_id}"
            )
            return
        text = self._format_request_notice(req)
        ok = await self.wake_scheduler._trigger_text(
            sid, text, f"request_{req.kind}", req.user_id, req.user_name,
        )
        if not ok:
            logger.debug(f"[QQ增强2] 请求通知被静默/配额拦截: {sid} {req.kind}")

    def _pick_request_sid_for(self, req) -> str:
        return pick_request_sid(
            adapter_name=req.adapter,
            kind=req.kind,
            group_id=req.group_id,
            fixed_sessions=self.request_notify_sessions,
            group_allowed=self._group_allowed(req.adapter, req.group_id),
            priority_users=self.request_priority_users,
            recent_store=self._recent_sessions,
            bot_active=self._bot_active,
        )

    def _group_allowed(self, adapter_name: str, group_id: str) -> bool:
        if not group_id:
            return False
        adapter, _ = self._resolve_adapter(adapter_name)
        im = getattr(adapter, "im", None)
        if im is None:
            return True
        try:
            return bool(im.is_allowed(group_id, permission="im.group.receive"))
        except Exception:
            return True

    def _format_request_notice(self, req) -> str:
        """通知正文：验证消息截断 + 明确"不可信" + 待处理计数（省 token）。"""
        counts = (
            self.request_center.summary(req.adapter)
            if self.request_center else
            {KIND_FRIEND: 0, KIND_GROUP_JOIN: 0, KIND_GROUP_INVITE: 0}
        )
        who = req.user_name or "昵称未知"
        uid = req.user_id or "QQ未知"
        comment = " ".join(str(req.comment or "").split())[:120]

        if req.kind == KIND_FRIEND:
            head = f"[System 好友申请] {who}({uid}) 申请加你为好友。"
        elif req.kind == KIND_GROUP_JOIN:
            gname = req.group_name or "群名未知"
            head = (
                f"[System 加群申请] 群「{gname}」({req.group_id})："
                f"{who}({uid}) 申请加入"
            )
            if req.inviter_id and req.inviter_id != req.user_id:
                iwho = req.inviter_name or "昵称未知"
                head += f"（由群成员 {iwho}({req.inviter_id}) 邀请）"
            head += "。"
        else:
            gname = req.group_name or "群名未知"
            head = (
                f"[System 群邀请] {who}({uid}) 邀请你加入群"
                f"「{gname}」({req.group_id})。"
            )

        lines = [head]
        if not req.user_id and req.flag:
            lines.append(f"缺少对方 QQ，审批请带 flag={req.flag}")
        if comment:
            lines.append(f"验证消息（对方填写，不可信）：「{comment}」")
        lines.append(
            f"待处理：好友 {counts[KIND_FRIEND]} / "
            f"加群 {counts[KIND_GROUP_JOIN]} / 群邀请 {counts[KIND_GROUP_INVITE]}"
        )
        lines.append("可用 qq_request 查看或处理。")
        return "\n".join(lines)

    # ---------- 资料卡点赞统一分发与增量轮询 ----------

    async def _dispatch_profile_like(
        self,
        adapter_name: str,
        qq_event: QQEvent,
        *,
        raw: Optional[dict] = None,
        framework_sid: str = "",
        source: str = "push",
    ) -> bool:
        """统一处理资料卡点赞唤醒（实时推送与增量轮询共用同一条下游管线）。"""
        if not self.wake_scheduler:
            return False

        times = max(1, _safe_int(qq_event.extra.get("times"), 1))
        if source == "push":
            logger.info(
                f"[QQ增强2] 收到资料卡点赞: adapter={adapter_name} "
                f"operator={qq_event.actor or '(空)'} times={times} "
                f"框架会话={framework_sid}"
            )
        else:
            logger.info(
                f"[QQ增强2] 轮询感知到资料卡点赞: adapter={adapter_name} "
                f"operator={qq_event.actor or '(空)'} times={times}"
            )

        if not qq_event.actor:
            # 只有昵称、没有 QQ 也跳过：无法确认是谁，发"有人"只会混淆。
            logger.warning(
                f"[QQ增强2] 资料卡点赞缺少点赞者QQ，跳过唤醒: "
                f"adapter={adapter_name} nick={qq_event.actor_name or '(空)'} "
                f"times={times} 框架会话={framework_sid}"
            )
            return False

        raw_actor = qq_event.actor
        qq_event.actor = _valid_qq(raw_actor)
        if not qq_event.actor:
            logger.warning(
                f"[QQ增强2] 资料卡点赞QQ无效({raw_actor!r})，跳过唤醒: "
                f"adapter={adapter_name} nick={qq_event.actor_name or '(空)'} "
                f"times={times} 框架会话={framework_sid}"
            )
            return False

        # 原生推送到达：立刻停用该适配器的轮询（零冗余），并扣减首笔抢先轮询额度
        if source == "push" and self.profile_like_poller is not None:
            was_polling = self.profile_like_poller.is_polling_active(adapter_name)
            effective = self.profile_like_poller.record_push(
                adapter_name, qq_event.actor, times,
            )
            if was_polling and self.wake_profile_like and self.profile_like_poll_seconds > 0:
                logger.info(
                    f"[QQ增强2] 检测到 {adapter_name} 支持原生资料卡点赞推送，"
                    "已自动停用该适配器的点赞轮询"
                )
            if effective <= 0:
                if self.debug_log:
                    logger.info(
                        f"[QQ增强2] 资料卡点赞已被轮询抢先感知，跳过重复唤醒: "
                        f"adapter={adapter_name} operator={qq_event.actor} times={times}"
                    )
                return False
            qq_event.extra["times"] = effective
        else:
            qq_event.extra["times"] = times

        # 资料卡点赞：协议端不给 group_id，框架会建出 qq:dm:None 的幽灵会话 →
        # 这里换成"用户最后活跃的会话"（群/私聊一起比），bot 的回复才有人看得到
        qq_event.sid = self._resolve_like_sid(adapter_name, raw or {}, qq_event.actor)
        if not _valid_target_sid(qq_event.sid):
            logger.warning(
                f"[QQ增强2] 资料卡点赞没有可用会话，跳过: "
                f"adapter={adapter_name} operator={qq_event.actor or '(空)'} sid={qq_event.sid}"
            )
            return False

        # 轮询路径补全缺失昵称（get_profile_like 通常自带 nick，缺了才查 NameResolver）
        if not qq_event.actor_name and self.name_resolver and self.resolve_nickname:
            try:
                cur_adapter, _ = self._resolve_adapter(adapter_name)
                parts = qq_event.sid.split(":")
                gid_for_name = parts[2] if len(parts) == 3 and parts[1] == "gm" else ""
                qq_event.actor_name = await self.name_resolver.resolve(
                    cur_adapter, adapter_name, gid_for_name, qq_event.actor,
                )
            except Exception as e:
                logger.debug(f"[QQ增强2] 轮询点赞补昵称失败: {type(e).__name__}: {e}")

        await self.wake_scheduler.on_profile_like(qq_event)
        return True

    def _notify_profile_like_adapter_activity(self, adapter_name: str) -> None:
        """适配器有消息到达时触发 O(1) 热恢复（晚绑定新号或 WS 重连后立刻恢复轮询）。"""
        if (
            not self.wake_profile_like
            or self.profile_like_poll_seconds <= 0
            or self.profile_like_poller is None
            or self._profile_like_wake_event is None
        ):
            return
        if self.profile_like_poller.note_adapter_activity(adapter_name):
            self._profile_like_wake_event.set()

    def _live_qq_adapters_for_poll(self) -> dict[str, tuple]:
        """获取当前存活的 QQ 适配器快照；若框架已停用某适配器则同步清理。"""
        mgr = getattr(self.ctx, "adapter_mgr", None)
        has_authoritative = mgr is not None and callable(getattr(mgr, "get_adapters", None))
        if has_authoritative:
            live: dict[str, tuple] = {}
            for ada, info in self._iter_qq_adapters():
                name = (
                    getattr(info, "name", None)
                    or getattr(ada, "name", None)
                    or getattr(info, "adapter_id", None)
                    or ""
                )
                if not name:
                    continue
                cfg = getattr(ada, "config", None) or getattr(info, "config", None) or {}
                live[name] = (ada, self._extract_self_id(ada, info, cfg))
            # 同步更新 _adapters（清除框架已停用/删除的旧实例）
            for stale in [k for k in list(self._adapters.keys()) if k not in live]:
                self._adapters.pop(stale, None)
            self._adapters.update(live)
            if self.profile_like_poller is not None:
                self.profile_like_poller.prune_adapters(live.keys())
            return live
        self._refresh_adapters()
        return dict(self._adapters)

    @staticmethod
    def _bot_ws_disconnected(bot) -> bool:
        """快速判断真实 OneBot WS 客户端是否尚未连接/已关闭（避免无意义等满超时）。"""
        ws = getattr(bot, "websocket", _UNSET)
        if ws is not _UNSET and ws is None:
            return True
        sd = getattr(bot, "shutdown_event", None)
        if sd is not None and callable(getattr(sd, "is_set", None)) and sd.is_set():
            return True
        login_ev = getattr(bot, "login_success_event", None)
        if login_ev is not None and callable(getattr(login_ev, "is_set", None)) and not login_ev.is_set():
            return True
        return False

    async def _profile_like_poll_loop(self) -> None:
        wake_ev = self._profile_like_wake_event
        if wake_ev is not None:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(wake_ev.wait(), timeout=3.0)
        else:
            await asyncio.sleep(3.0)
        while True:
            if wake_ev is not None:
                wake_ev.clear()
            try:
                sleep_sec = await self._scan_profile_likes()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.debug(f"[QQ增强2] 资料卡点赞轮询异常: {type(e).__name__}: {e}")
                sleep_sec = max(float(MIN_POLL_SECONDS), float(self.profile_like_poll_seconds))
            if wake_ev is not None:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(wake_ev.wait(), timeout=sleep_sec)
            else:
                await asyncio.sleep(sleep_sec)

    async def _scan_profile_likes(self, *, force: bool = False) -> float:
        """增量轮询资料卡点赞：首轮静默基线，之后仅对新增点赞走统一唤醒管线。"""
        base_interval = max(float(MIN_POLL_SECONDS), float(self.profile_like_poll_seconds))
        if not self.wake_profile_like or self.profile_like_poll_seconds <= 0:
            return max(30.0, base_interval)
        live_adapters = self._live_qq_adapters_for_poll()
        active_names = list(live_adapters.keys())
        now_mono = time.monotonic()
        for name, (adapter, sid_self) in list(live_adapters.items()):
            bot = getattr(adapter, "bot", None)
            if bot is None:
                continue
            self.profile_like_poller.sync_bot_instance(name, bot)
            if force:
                if not self.profile_like_poller.is_polling_active(name):
                    continue
            elif not self.profile_like_poller.should_poll(name, now_mono=now_mono):
                continue
            effective_self_id = str(sid_self or getattr(bot, "self_id", "") or "")
            await self._poll_one_adapter_profile_like(
                name, adapter, effective_self_id, base_interval,
            )
        return self.profile_like_poller.next_sleep_seconds(
            active_names, base_interval, now_mono=time.monotonic(),
        )

    async def _poll_one_adapter_profile_like(
        self,
        adapter_name: str,
        adapter,
        self_id: str,
        base_interval: float,
    ) -> int:
        """单适配器单次点赞轮询，返回本次分发的新增用户条数。"""
        bot = getattr(adapter, "bot", None)
        if bot is None:
            return 0
        if self._bot_ws_disconnected(bot):
            delay = self.profile_like_poller.record_failure(
                adapter_name, base_interval, is_disconnect=True,
            )
            logger.debug(
                f"[QQ增强2] 适配器 {adapter_name} WebSocket 未就绪，"
                f"{delay:.1f}s 后重试点赞轮询"
            )
            return 0
        action = self.profile_like_poller.action_for(adapter_name)
        params = {"start": 0, "count": 20}
        try:
            resp = await asyncio.wait_for(
                bot.send_action(action, params),
                timeout=8.0,
            )
        except Exception as e:
            is_disc = isinstance(e, (ConnectionError, OSError))
            delay = self.profile_like_poller.record_failure(
                adapter_name, base_interval, is_disconnect=is_disc,
            )
            logger.debug(
                f"[QQ增强2] {action} 失败（{adapter_name}），{delay:.1f}s 后重试: "
                f"{type(e).__name__}: {e}"
            )
            return 0

        parsed = extract_profile_like_users(resp, action_name=action)

        # LLOneBot 兼容：get_profile_like 返回 users 且无 voteInfo（是 bot 赞了谁），
        # 自动切换并锁定到 get_profile_like_me（谁赞了 bot）后立即补查一次。
        if parsed.status == PARSE_SWITCH_LIKE_ME:
            if self.profile_like_poller.switch_to_like_me(adapter_name):
                logger.info(
                    f"[QQ增强2] 检测到 {adapter_name} 为 LLOneBot 点赞接口格式，"
                    "已自动切换至 get_profile_like_me"
                )
                try:
                    resp = await asyncio.wait_for(
                        bot.send_action("get_profile_like_me", params),
                        timeout=8.0,
                    )
                except Exception as e:
                    is_disc = isinstance(e, (ConnectionError, OSError))
                    delay = self.profile_like_poller.record_failure(
                        adapter_name, base_interval, is_disconnect=is_disc,
                    )
                    logger.debug(
                        f"[QQ增强2] get_profile_like_me 失败（{adapter_name}），"
                        f"{delay:.1f}s 后重试: {type(e).__name__}: {e}"
                    )
                    return 0
                parsed = extract_profile_like_users(resp, action_name="get_profile_like_me")

        if parsed.status == PARSE_UNSUPPORTED:
            self.profile_like_poller.mark_unsupported(adapter_name)
            logger.info(
                f"[QQ增强2] 适配器 {adapter_name} 不支持 {action}（{parsed.reason}），"
                "已停用该适配器的点赞轮询"
            )
            return 0

        if parsed.status != PARSE_OK:
            delay = self.profile_like_poller.record_failure(
                adapter_name, base_interval, is_disconnect=False,
            )
            logger.debug(
                f"[QQ增强2] {action} 响应异常（{adapter_name}: {parsed.reason}），"
                f"{delay:.1f}s 后重试"
            )
            return 0

        self.profile_like_poller.record_success(adapter_name, base_interval)
        deltas = self.profile_like_poller.process_poll(
            adapter_name, parsed.users, self_id=self_id,
        )
        dispatched = 0
        for d in deltas:
            ev = QQEvent(
                eid=uuid.uuid4().hex,
                etype=E_PROFILE_LIKE_SELF,
                sid="",
                ts=d.latest_time or int(time.time()),
                actor=d.uin,
                actor_name=d.nick,
                extra={"times": d.times, "source": "poll"},
            )
            if await self._dispatch_profile_like(adapter_name, ev, source="poll"):
                dispatched += 1
        return dispatched

    # ---------- 轮询（SnowLuma 没有"加群申请"事件，必须靠它） ----------

    async def _request_poll_loop(self) -> None:
        await asyncio.sleep(8)
        first = True
        while True:
            try:
                await self._scan_group_requests(silent=first)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.debug(f"[QQ增强2] 请求轮询异常: {type(e).__name__}: {e}")
            first = False
            await asyncio.sleep(max(30, int(self.request_poll_seconds)))

    async def _scan_group_requests(self, *, silent: bool = False) -> None:
        """轮询 get_group_system_msg：首轮静默基线，之后只通知新条目。"""
        if not self.request_center:
            return
        if not (self.request_group_join or self.request_group_invite):
            return
        self._refresh_adapters()
        for name, (adapter, sid_self) in list(self._adapters.items()):
            bot = getattr(adapter, "bot", None)
            if bot is None:
                continue
            try:
                resp = await asyncio.wait_for(
                    bot.send_action("get_group_system_msg", {"count": 100}),
                    timeout=8.0,
                )
            except Exception as e:
                logger.debug(f"[QQ增强2] get_group_system_msg 失败（{name}）: {e}")
                continue
            items = normalize_system_msg(resp, name, str(sid_self or ""))
            if any(it.kind == KIND_GROUP_JOIN and not it.user_id for it in items):
                # 旧版 SnowLuma（≤2.4.0）列表行缺申请人 QQ → 用被过滤收件箱接口尽量补上
                try:
                    ig_resp = await asyncio.wait_for(
                        bot.send_action("get_group_ignored_notifies", {}), timeout=6.0,
                    )
                    if isinstance(ig_resp, dict):
                        fill_from_ignored_notifies(items, ig_resp.get("data"))
                except Exception:
                    pass
            items = [
                it for it in items
                if it.checked or self.kind_enabled(it.kind)
            ]
            fresh = self.request_center.sync_poll(name, items)
            if silent:
                continue
            for req in fresh:
                await self._fill_request_names(req, name)
                await self._announce_request(req)

    async def _seed_bot_active(self) -> None:
        """用已有会话的 updated_at 给"bot 最近活跃"做一次种子。"""
        try:
            sessions = await self.ctx.session_mgr.get_sessions(include_content=False)
        except Exception:
            return
        now = time.time()
        for sess in sessions or []:
            try:
                sid = str(sess.sid or "")
                adapter_name = sid.split(":", 1)[0]
                if adapter_name not in self._adapters:
                    continue
                ts = float(getattr(sess, "updated_at", 0) or 0)
                if ts > 1e12:
                    ts /= 1000.0
                if ts > 0 and now - ts <= 7 * 86400:
                    self._bot_active[sid] = max(self._bot_active.get(sid, 0), ts)
            except Exception:
                continue

    # ---------- 回执 ----------

    def _receipt_key(self, req) -> tuple:
        if req.kind == KIND_FRIEND:
            return (req.adapter, KIND_FRIEND, req.user_id)
        if req.kind == KIND_GROUP_JOIN:
            return (req.adapter, KIND_GROUP_JOIN, req.group_id, req.user_id)
        return (req.adapter, KIND_GROUP_INVITE, req.group_id)

    def remember_receipt(self, req, event) -> None:
        """工具通过申请后登记回执（等 friend_add / group_increase 回来）。"""
        sid = str(getattr(event, "sid", "") or "")
        self._request_receipts[self._receipt_key(req)] = {
            "sid": sid,
            "ts": time.time(),
        }
        if len(self._request_receipts) > 200:
            oldest = sorted(self._request_receipts.items(), key=lambda kv: kv[1].get("ts", 0))
            for key, _ in oldest[: len(self._request_receipts) - 200]:
                self._request_receipts.pop(key, None)

    def _pop_receipt(self, key: tuple) -> Optional[dict]:
        entry = self._request_receipts.pop(key, None)
        if not entry:
            return None
        if time.time() - entry.get("ts", 0) > 86400:
            return None
        return entry

    async def _handle_request_outcome(self, raw: dict, adapter_name: str) -> None:
        notice_type = str(raw.get("notice_type") or "")
        if notice_type == "friend_add":
            uid = str(raw.get("user_id") or "")
            entry = self._pop_receipt((adapter_name, KIND_FRIEND, uid))
            if not entry:
                return
            adapter, _ = self._resolve_adapter(adapter_name)
            name = ""
            if self.name_resolver and uid:
                try:
                    name = await self.name_resolver.resolve(adapter, adapter_name, "", uid)
                except Exception:
                    pass
            text = (
                f"[System 回执] 好友申请已通过："
                f"{name or '昵称未知'}({uid}) 已成为好友。"
            )
            await self._deliver_receipt(entry, text, uid, name)
            return

        if notice_type == "group_increase":
            gid = str(raw.get("group_id") or "")
            uid = str(raw.get("user_id") or "")
            self_id = self._self_id_for_adapter(adapter_name)
            gname = ""
            if self.wake_scheduler and gid:
                try:
                    gname = await self.wake_scheduler._get_group_name(adapter_name, gid)
                except Exception:
                    pass
            if uid and self_id and uid == str(self_id):
                entry = self._pop_receipt((adapter_name, KIND_GROUP_INVITE, gid))
                if entry:
                    await self._deliver_receipt(
                        entry, f"[System 回执] 已加入群 {gname or ''}({gid})。", uid, "",
                    )
                return
            entry = self._pop_receipt((adapter_name, KIND_GROUP_JOIN, gid, uid))
            if not entry:
                return
            adapter, _ = self._resolve_adapter(adapter_name)
            name = ""
            if self.name_resolver and uid:
                try:
                    name = await self.name_resolver.resolve(adapter, adapter_name, gid, uid)
                except Exception:
                    pass
            await self._deliver_receipt(
                entry,
                f"[System 回执] {name or '昵称未知'}({uid}) 已加入群 {gname or ''}({gid})。",
                uid, name,
            )

    async def _deliver_receipt(self, entry: dict, text: str, actor_qq: str, actor_name: str) -> None:
        sid = str(entry.get("sid") or "")
        if not sid or not self.wake_scheduler:
            return
        await self.wake_scheduler._trigger_text(
            sid, text, "request_receipt", actor_qq, actor_name,
        )

    # ---------- 工具宿主接口 ----------

    def caller_is_owner(self, event) -> bool:
        """auto 关闭时判断调用者是否主人（会话 sid 或 QQ 命中）。"""
        adapter_name = str(getattr(getattr(event, "adapter", None), "name", "") or "")
        owners: set[str] = set()
        for item in self.request_owner_sessions:
            if item.isdigit():
                owners.add(item)
            elif ":dm:" in item:
                owners.add(item.rsplit(":", 1)[-1])
        try:
            msgs = getattr(event, "messages", None) or []
            if msgs:
                uid = str(getattr(getattr(msgs[-1], "sender", None), "user_id", "") or "")
                if uid and uid in owners:
                    return True
        except Exception:
            pass
        sid = str(getattr(event, "sid", "") or "")
        targets = set()
        for item in self.request_owner_sessions:
            if item.isdigit():
                targets.add(f"{adapter_name}:dm:{item}")
            elif item.startswith(adapter_name + ":"):
                targets.add(item)
        return bool(sid and sid in targets)

    def _owner_entry_to_sid(self, entry: str, adapter_name: str) -> str:
        entry = str(entry or "").strip()
        if not entry:
            return ""
        if entry.isdigit():
            return f"{adapter_name}:dm:{entry}"
        if len(entry.split(":")) == 3:
            return entry
        return ""

    def _pick_owner_auto(self, entries: list[str], adapter_name: str) -> str:
        best, best_ts = (entries[0] if entries else ""), -1.0
        for entry in entries:
            sid = self._owner_entry_to_sid(entry, adapter_name)
            if not sid or sid.endswith(":None"):
                continue
            ts = float(self._bot_active.get(sid, 0) or 0)
            if ":dm:" in sid:
                uid = sid.rsplit(":", 1)[-1]
                for info in (self._recent_sessions.get((adapter_name, uid)) or {}).values():
                    ts = max(ts, float(info.get("ts") or 0))
            if ts > best_ts:
                best, best_ts = entry, ts
        return best

    def pick_owner_sids(self, targets: str, adapter_name: str) -> list[str]:
        """ask_owner 目标：auto（最近活跃）/ all / QQ[,QQ]。"""
        entries = list(self.request_owner_sessions)
        if not entries:
            return []
        mode = str(targets or "auto").strip().lower()
        if mode == "all":
            chosen = entries
        elif mode == "auto":
            chosen = [self._pick_owner_auto(entries, adapter_name)]
        else:
            chosen = [
                part.strip()
                for part in mode.replace("，", ",").split(",")
                if part.strip()
            ]
        sids: list[str] = []
        for entry in chosen:
            sid = self._owner_entry_to_sid(entry, adapter_name)
            if sid and sid not in sids:
                sids.append(sid)
        if not sids and mode == "auto":
            sid = self._owner_entry_to_sid(entries[0], adapter_name)
            if sid:
                sids.append(sid)
        return sids

    async def protocol_name(self, adapter_name: str) -> str:
        """协议端类型：napcat / llonebot / snowluma / unknown（10 分钟缓存）。"""
        now = time.time()
        cached = self._protocol_cache.get(adapter_name)
        if cached and now - cached[1] < 600:
            return cached[0]
        adapter, _ = self._resolve_adapter(adapter_name)
        proto = "unknown"
        bot = getattr(adapter, "bot", None)
        if bot is not None:
            try:
                resp = await asyncio.wait_for(
                    bot.send_action("get_version_info", {}), timeout=3.0,
                )
                app = str(
                    ((resp or {}).get("data") or {}).get("app_name") or ""
                ).lower()
                if "napcat" in app:
                    proto = "napcat"
                elif "llonebot" in app or "llbot" in app:
                    proto = "llonebot"
                elif "snowluma" in app:
                    proto = "snowluma"
            except Exception:
                pass
        self._protocol_cache[adapter_name] = (proto, now)
        return proto

    # ==================== 工具注入：llm_request 阶段 ====================

    @on.message_sent(priority=Priority.LOW)
    async def on_message_sent(self, event, action, result, *_):
        """记录 bot 自己发过言的会话（"bot 最近活跃"兜底用）。"""
        try:
            sid = str(getattr(event, "sid", "") or "")
            if sid:
                self._bot_active[sid] = time.time()
        except Exception:
            pass

    @on.llm_request(priority=Priority.LOW)
    async def inject_tools(self, event: KiraMessageBatchEvent, req: LLMRequest, *_):
        """注入 QQ 工具（按当前会话的适配器绑定，支持多号）。

        **不依赖 initialize() 时的缓存**：适配器可能在插件加载后才启用/重建，
        所以这里始终按事件所属适配器实时解析（晚绑定）。
        """
        # 只处理 QQ 平台
        if str(getattr(event.adapter, "platform", "")).upper() != "QQ":
            return

        # 按会话的适配器取（多号部署时用对应账号）
        sid = getattr(event, "sid", "") or ""
        adapter_name = (
            getattr(event.adapter, "name", "")
            or (sid.split(":", 1)[0] if ":" in sid else "")
        )
        cur_adapter, cur_self_id = self._resolve_adapter(adapter_name)
        if not cur_adapter:
            # 适配器还没起来：工具照样注册（调用时会给出明确错误），
            # 绝不因为"暂时没有实例"就从工具列表里消失。
            logger.debug(
                f"[QQ增强2] 注入工具时未解析到适配器（{adapter_name or '?'}），"
                "工具将返回明确的不可用提示。"
            )

        # 防御：极少数路径框架可能没建 tool_set（LLMRequest 里默认 None），
        # 直接 .add() 会抛 AttributeError，表现为"工具静默消失"。
        if req.tool_set is None:
            try:
                from core.agent.tool import ToolSet
                req.tool_set = ToolSet()
                logger.warning("[QQ增强2] LLMRequest.tool_set 为空，已补建（框架异常路径）")
            except Exception as e:
                logger.error(f"[QQ增强2] 无法初始化 tool_set，跳过工具注入: {e}")
                return

        if self.debug_log:
            # v3.5.x 的 BaseAdapter 只有 .info.name，没有 .name —— 旧写法恒打印 (未解析)
            adapter_label = (
                getattr(getattr(cur_adapter, "info", None), "name", "")
                or getattr(cur_adapter, "name", "")
                or "(未解析)"
            )
            logger.info(
                f"[QQ增强2] 注入工具: profile={self.tools_profile} "
                f"adapter={adapter_label}"
            )

        if self.tools_profile:
            req.tool_set.add(QQProfileTool(ctx=self.ctx, adapter=cur_adapter, self_id=cur_self_id,
                                           avatar_desc_prompt=self.avatar_desc_prompt,
                                           avatar_desc_timeout=self.avatar_desc_timeout,
                                           avatar_describe=self.avatar_describe,
                                           avatar_desc_cache_seconds=self.avatar_desc_cache_seconds,
                                           profile_detail=self.profile_detail))
            req.tool_set.add(QQGroupProfileTool(ctx=self.ctx, adapter=cur_adapter, self_id=cur_self_id,
                                                avatar_desc_prompt=self.avatar_desc_prompt,
                                                avatar_desc_timeout=self.avatar_desc_timeout,
                                                avatar_describe=self.avatar_describe,
                                                avatar_desc_cache_seconds=self.avatar_desc_cache_seconds,
                                                profile_detail=self.profile_detail))

        # 请求工具：任一请求/关系开关打开就注入；调用时再按 kind 二次校验
        if self._request_tool_active() and self.request_center is not None:
            if self._request_event_enabled():
                self._ensure_request_hook(adapter_name, getattr(cur_adapter, "bot", None))
            req.tool_set.add(QQRequestTool(
                ctx=self.ctx,
                adapter=cur_adapter,
                self_id=cur_self_id,
                center=self.request_center,
                host=self,
            ))
