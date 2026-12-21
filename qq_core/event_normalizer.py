"""事件归一化：三家协议端（NapCat/LLOoneBot/SnowLuma）的 notice 事件 → 统一 QQEvent。

设计要点：
- 只处理框架 publish 的 notice 事件（raw_message 完整保留）。
- 归一化输出纯 dict 字段（轻量、可 JSON 序列化）。
- 昵称缺失时回退到 QQ 号，绝不留空。
- 性能：纯 dict 解析，无 IO，单事件 < 0.1ms。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class QQEvent:
    """归一化后的 QQ 社会事件。

    Attributes:
        eid: 事件唯一 ID（uuid4 hex）。
        etype: 事件类型，见 ETYPES。
        sid: 会话 ID（adapter:gm:group_id）。
        ts: unix 秒。
        actor: 发起人 QQ（无则空串）。
        actor_name: 发起人昵称/群名片（best-effort，绝不空）。
        target: 目标 QQ（无则空串）。
        target_name: 目标昵称（best-effort，绝不空）。
        extra: 类型特有字段（emoji_id/count/duration/message_id/operator...）。
    """

    eid: str
    etype: str
    sid: str
    ts: int
    actor: str = ""
    actor_name: str = ""
    target: str = ""
    target_name: str = ""
    extra: dict = field(default_factory=dict)


# 事件类型常量（渲染与唤醒共用）
E_POKE = "poke"
E_EMOJI_LIKE = "emoji_like"
E_BAN = "group_ban"
E_UNBAN = "group_unban"
E_MEMBER_DECREASE = "member_decrease"
E_RECALL = "recall"
E_TITLE = "title"
E_CARD = "card"
E_ADMIN = "admin"
E_PROFILE_LIKE_SELF = "profile_like_self"
E_KICKED_SELF = "kicked_self"
E_TITLE_SELF = "title_self"
E_EMOJI_LIKE_SELF = "emoji_like_self"

ETYPES = frozenset({
    E_POKE, E_EMOJI_LIKE, E_BAN, E_UNBAN, E_MEMBER_DECREASE, E_RECALL,
    E_TITLE, E_CARD, E_ADMIN, E_PROFILE_LIKE_SELF, E_KICKED_SELF,
    E_TITLE_SELF, E_EMOJI_LIKE_SELF,
})


def involves_self(ev: QQEvent, self_id: str) -> bool:
    """判断事件是否与机器人自己有关（自己是发起者或目标）。

    **群动态的语义是"其他用户之间发生了什么"**——凡是涉及 bot 自己的事件
    （别人戳 bot、bot 禁言别人、bot 的群名片被改、别人给 bot 的消息贴表情……）
    都不应该进入环境摘要：这些事 bot 自己已经知道（或由专门的唤醒通道推送），
    再写进动态只会污染上下文，并让模型误以为"群里有人在对我做某事"。

    Args:
        ev: 归一化后的事件。
        self_id: 机器人自己的 QQ 号（空串表示未知 → 无法判定，保守放行）。

    Returns:
        True = 事件涉及自己；False = 纯他人之间的事件。
    """
    s = str(self_id or "").strip()
    if not s:
        return False
    if ev.actor and str(ev.actor) == s:
        return True
    if ev.target and str(ev.target) == s:
        return True
    return False


def _s(v: Any) -> str:
    """安全转字符串（None → 空串）。"""
    if v is None:
        return ""
    return str(v)


def _uid(raw: dict, *keys: str) -> str:
    """从 raw_message 取第一个非空字段并归一化为 QQ 号字符串。"""
    for k in keys:
        v = raw.get(k)
        if v is not None and v != "":
            return str(v)
    return ""

_INVALID_QQ = frozenset({"", "0", "none", "null"})

def _valid_qq(value: Any) -> str:
    """0/None/null/空串不是有效 QQ，统一归一化为空串。"""
    text = _s(value).strip()
    return "" if text.lower() in _INVALID_QQ else text


def _nick(raw: dict, *keys: str) -> str:
    for k in keys:
        v = raw.get(k)
        if v:
            return str(v)
    return ""


def _extract_poke_texts(raw: dict) -> tuple[str, str]:
    """提取戳一戳的「动作」与「后缀」文案（兼容三家协议端）。

    Args:
        raw: 原始 notice。

    Returns:
        (action_text, suffix_text)，取不到时为空串。
    """
    # 1. NapCat：raw_info[2].txt / raw_info[4].txt
    raw_info = raw.get("raw_info")
    if isinstance(raw_info, list) and len(raw_info) > 4:
        try:
            act = raw_info[2].get("txt") if isinstance(raw_info[2], dict) else ""
            suf = raw_info[4].get("txt") if isinstance(raw_info[4], dict) else ""
            if act or suf:
                return str(act or ""), str(suf or "")
        except Exception:
            pass
    # 2. SnowLuma / LLOneBot：action / suffix
    act = _nick(raw, "action", "action_str")
    suf = _nick(raw, "suffix", "suffix_str")
    return act, suf


def normalize_notice(
    raw: dict,
    *,
    sid: str,
    self_id: str,
    group_id: str = "",
    now: Optional[int] = None,
    name_resolver=None,
    collect_self_ban: bool = False,
    collect_self_unban: bool = False,
) -> Optional[QQEvent]:
    """把一条 OneBot notice 原始事件归一化为 QQEvent。

    Args:
        raw: 原始 OneBot 事件 dict。
        sid: 会话 ID。
        self_id: 机器人自己的 QQ 号（用于判定"与自己有关"）。
        group_id: 群号（群聊事件必填）。
        now: 当前时间戳（默认 time.time()）。
        collect_self_ban: 是否记录 **bot 自己的禁言操作**（配置项，默认关）。
        collect_self_unban: 是否记录 **bot 自己的解禁操作**（配置项，默认关）。
        name_resolver: 可选 async 回调 (qq, group_id) -> name，用于补昵称。

    Returns:
        QQEvent 或 None（非目标类型/无法归一化）。
    """
    if not isinstance(raw, dict):
        return None

    notice_type = raw.get("notice_type") or ""
    sub_type = raw.get("sub_type") or ""
    user_id = _uid(raw, "user_id")
    target_id = _uid(raw, "target_id")
    operator_id = _uid(raw, "operator_id")
    # time 可能是字符串/异常值 → 安全转换，失败则用当前时间
    _raw_ts = raw.get("time") or (now if now is not None else time.time())
    try:
        ts = int(float(_raw_ts))
    except (TypeError, ValueError):
        ts = int(now if now is not None else time.time())
    self_id = _s(self_id)

    # ---- 戳一戳 ----
    if notice_type == "notify" and sub_type == "poke":
        # 群 poke 或好友 poke
        #
        # **发起者 ≠ user_id（私聊）**：这是 SnowLuma 的字段语义，不是笔误——
        #   · SnowLuma `convertFriendPoke`：
        #       user_id   = peerUin   ← **会话对端**（私聊里永远是好友，不是发起者）
        #       sender_id = senderUin ← 真正的发起者
        #       target_id = targetUin ← 真正的被戳者
        #     （packages/onebot/src/event-converter/to-notice.ts:128-139，
        #       协议层 packages/protocol/src/msg-push/decoders/event-0x210.ts:decodeFriendPoke）
        #   · NapCat / LLOneBot 私聊：user_id = 发起者，无 sender_id。
        # 实机踩坑（2026-11-18 10:20）：bot 主动戳周武 → SnowLuma 报
        #   user_id=990000001(周武/peer) sender_id=990000007(bot) target_id=990000001
        # 旧代码只看 user_id ⇒ 记成"周武 戳了戳 周武"，既冤枉用户又污染私聊上下文。
        # 群 poke 三家都用 user_id=发起者（SnowLuma group_poke: userUin=uin_str1=actor），
        # 所以只在**非群聊**时才改用 sender_id。
        is_group_ctx = bool(raw.get("group_id"))
        actor = user_id
        if not is_group_ctx:
            sender = _uid(raw, "sender_id")
            if sender:
                actor = sender
        #
        # **只保留"其他用户 → 其他用户"**：
        #   · 别人戳 bot：框架自己会构造 `[Poke 用户X(昵称)戳了戳你]` 并置
        #     is_mentioned=True（core/adapter/src/qq/im.py:454-475）→ 唤醒由框架负责；
        #     我们再记一条群动态就变成"群里有人戳紫小贱"，是重复且无用的信息。
        #   · bot 戳别人 / bot 戳自己：bot 自己的动作，无信息量（私聊踩坑来源同上）。
        if target_id and target_id == self_id:
            return None
        if actor and actor == self_id:
            return None
        et = E_POKE
        # 戳一戳的动作文案：三家协议端字段不同
        #   · NapCat    : msg["raw_info"][2]["txt"] / [4]["txt"]
        #   · SnowLuma  : msg["action"] / msg["suffix"]
        #   · LLOneBot  : msg["action"] / msg["suffix"]（部分版本带 raw_info）
        act, suf = _extract_poke_texts(raw)
        extra = {"raw_action": act, "raw_suffix": suf}
        return QQEvent(
            eid=_eid(), etype=et, sid=sid, ts=ts,
            actor=actor, target=target_id, extra=extra,
        )

    # ---- 贴表情 ----
    if notice_type == "group_msg_emoji_like":
        # is_add=False 表示"取消表情"（取消回应），不是贴表情
        # SnowLuma 的 sub_type 为 "add"/"remove"，NapCat/LLOneBot 用 is_add 字段
        is_add = raw.get("is_add", True)
        if is_add is False or sub_type in ("remove", "del", "unlink"):
            return None
        # bot 自己给别人贴表情：自己的动作，不记录
        # （"别人给 bot 的消息贴表情"在 main.py 里按 message_id 反查后走唤醒通道，
        #   不经过这里；这里只能判断操作者。）
        if user_id and user_id == self_id:
            return None
        likes = raw.get("likes") or []
        emoji_ids = []
        total_count = 0
        for lk in likes:
            if isinstance(lk, dict):
                eid = _s(lk.get("emoji_id"))
                if eid:
                    emoji_ids.append(eid)
                try:
                    total_count += int(lk.get("count") or 1)
                except (TypeError, ValueError):
                    total_count += 1
        extra = {
            "message_id": _uid(raw, "message_id"),
            "message_seq": _s(raw.get("message_seq")),
            "emoji_ids": emoji_ids,
            "count": total_count or 1,
            "is_add": True,
            "sub_type": sub_type,
        }
        # 判定是否给自己贴：需 message_locator 反查（此处只做归一化，唤醒判定在 scheduler）
        return QQEvent(eid=_eid(), etype=E_EMOJI_LIKE, sid=sid, ts=ts,
                       actor=user_id, extra=extra)

    # ---- 禁言/解禁 ----
    if notice_type == "group_ban":
        duration = raw.get("duration") or 0
        try:
            duration = int(duration)
        except (TypeError, ValueError):
            duration = 0
        et = E_UNBAN if sub_type == "lift_ban" else E_BAN
        # 自己被禁言/解禁 → 归 QQ增强1 处理，我们不重复
        if user_id and user_id == self_id:
            return None
        # bot 自己禁言/解禁别人 → 默认是自己的动作，不进动态；
        # 开启 collect_self_ban 后用 self_action 标记放行（供"自动禁言系统"复盘）。
        if operator_id and operator_id == self_id:
            # 禁言/解禁是**两个独立开关**：
            #   · 禁言关闭、解禁开启时，仍要把解禁事件收进来——
            #     它要用来给上面的禁言条目配对显示"（已解除）"，否则会显示成"还在禁言中"。
            #     是否单独成行由渲染层 show_self_unban 决定。
            want = collect_self_ban if et == E_BAN else (collect_self_ban or collect_self_unban)
            if not want:
                return None
            return QQEvent(eid=_eid(), etype=et, sid=sid, ts=ts,
                           actor=operator_id, target=user_id,
                           extra={"duration": duration, "self_action": True})
        return QQEvent(eid=_eid(), etype=et, sid=sid, ts=ts,
                       actor=operator_id, target=user_id,
                       extra={"duration": duration})

    # ---- 成员减少 ----
    if notice_type == "group_decrease":
        sub = sub_type or ""
        target = user_id
        # 自己被踢 → 唤醒（QQ增强1 也会处理，两边互不冲突：我们只负责"群动态以外"的提醒）
        if target and target == self_id and sub in ("kick", "kick_me"):
            return QQEvent(eid=_eid(), etype=E_KICKED_SELF, sid=sid, ts=ts,
                           actor=operator_id, target=user_id,
                           extra={"sub_type": sub})
        # bot 自己退群 / 被移出（非 kick 语义）→ 自己的动作，不记录
        if target and target == self_id:
            return None
        return QQEvent(eid=_eid(), etype=E_MEMBER_DECREASE, sid=sid, ts=ts,
                       actor=operator_id, target=user_id,
                       extra={"sub_type": sub})

    # ---- 撤回 ----
    if notice_type in ("group_recall", "friend_recall"):
        # bot 自己撤回消息 → 自己的动作，无需标注也无需进群动态
        # | 说明：撤回改写只处理 role=user 的历史消息，assistant（bot 自己）不会被标注
        if operator_id and operator_id == self_id:
            return None
        is_group = notice_type == "group_recall"
        # 私聊撤回的 user_id 是**会话对端**（SnowLuma decodeFriendRecall 注释明确：
        # 138/139 两个方向都取 fromUid/toUid 的对端），**不是撤回的人**：
        #   · 好友撤回自己的消息 → 对端=好友，碰巧等于作者
        #   · bot 撤回自己的消息 → 对端还是好友 ⇒ 旧代码会报"好友撤回了一条消息"（错）
        # 所以私聊不把对端当 target，真正作者交给 main.py 用 message_locator 台账判定。
        if is_group:
            actor, target, peer = operator_id, user_id, ""
        else:
            actor, target, peer = "", "", user_id
        return QQEvent(eid=_eid(), etype=E_RECALL, sid=sid, ts=ts,
                       actor=actor, target=target,
                       extra={
                           "message_id": _uid(raw, "message_id"),
                           "message_seq": _s(raw.get("message_seq")),
                           "sub_type": sub_type,
                           "is_group": is_group,
                           "peer": peer,
                       })

    # ---- 资料卡点赞 ----
    if notice_type == "notify" and sub_type == "profile_like":
        times = raw.get("times") or 1
        try:
            times = int(times)
        except (TypeError, ValueError):
            times = 1
        # 点赞者字段：NapCat/SnowLuma 用 operator_id；部分实现（LLOneBot 变体）
        # 可能放在 user_id → 兜底，避免 actor 为空导致会话解析成 `dm:`
        who = _valid_qq(operator_id) or _valid_qq(user_id) or _valid_qq(target_id)
        return QQEvent(eid=_eid(), etype=E_PROFILE_LIKE_SELF, sid=sid, ts=ts,
                       actor=who, extra={"times": times})

    # ---- 头衔授予 ----
    if notice_type == "notify" and sub_type == "title":
        title = _s(raw.get("title"))
        # 自己的头衔被改 → 唤醒级事件（此前 E_TITLE_SELF 是死常量，永远不产生，
        # 导致 wake_title 开关完全失效 + "紫小贱被授予头衔" 混进群动态）
        if user_id and user_id == self_id:
            return QQEvent(eid=_eid(), etype=E_TITLE_SELF, sid=sid, ts=ts,
                           actor=operator_id, target=user_id,
                           extra={"title": title})
        return QQEvent(eid=_eid(), etype=E_TITLE, sid=sid, ts=ts,
                       target=user_id,
                       extra={"title": title})

    # ---- 名片更新 ----
    if notice_type == "group_card":
        # bot 自己的群名片被改 → 与自己相关，不进群动态
        if user_id and user_id == self_id:
            return None
        return QQEvent(eid=_eid(), etype=E_CARD, sid=sid, ts=ts,
                       target=user_id,
                       extra={"card_new": _s(raw.get("card_new")),
                              "card_old": _s(raw.get("card_old"))})

    # ---- 管理员变动 ----
    if notice_type == "group_admin":
        # bot 自己的管理员身份变动 → 与自己相关，不进群动态
        if user_id and user_id == self_id:
            return None
        return QQEvent(eid=_eid(), etype=E_ADMIN, sid=sid, ts=ts,
                       target=user_id, extra={"sub_type": sub_type})

    return None


def _eid() -> str:
    import uuid
    return uuid.uuid4().hex