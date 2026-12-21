"""请求中心：把三家 OneBot 的好友申请 / 加群申请 / 群邀请归一化、缓存、去重。

设计要点
--------
1. **纯逻辑**：本模块不做网络请求、不发消息，方便单测；
   协议差异（NapCat / LLOneBot / SnowLuma 1.14 / 2.x 的字段坑）集中在这里。
2. **字段语义**（已用三家源码交叉验证）：
   - `user1` / `target` = 被邀请/申请的主体；`user2` / `invitor` = 邀请人；
     `actionUser` = 处理人。
   - NapCat / LLOneBot 的 `get_group_system_msg`：
     * `join_requests`：NapCat **没有 `requester_uin`**，申请人 QQ 在
       （名字起错的）`invitor_uin` 里；LLOneBot 两者都有。
     * `invited_requests`：`invitor_uin` 在两家都取 user1（= bot 自己，**错的**），
       真正的邀请人在 `actor`（= user2）或事件 `user_id` 里。
   - SnowLuma：统一数组，`requester_uin` 对邀请就是邀请人；flag 是
     `slreq:1:seq:gid:eventType:filtered`，eventType 2/22 = 邀请。
3. **只信 `checked`**：绝不用 `actor` 判断"是否已处理"（群管插件的 P0 bug）。
4. **去重**：`(adapter, kind, flag)` 为键；pending 内永不重复通知，
   已处理的 flag 保留 7 天，防止轮询反复提醒。
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

from core.plugin import logger

KIND_FRIEND = "friend"
KIND_GROUP_JOIN = "group_join"
KIND_GROUP_INVITE = "group_invite"

KIND_LABELS = {
    KIND_FRIEND: "好友申请",
    KIND_GROUP_JOIN: "加群申请",
    KIND_GROUP_INVITE: "群邀请",
}

# pending / seen 的默认寿命：7 天
DEFAULT_TTL_SECONDS = 7 * 24 * 3600
# 同一 flag 的"防重复通知"窗口（事件 + 轮询同时到达时靠它兜底）
DEFAULT_DEDUPE_SECONDS = 300
MAX_PENDING = 200
MAX_SEEN = 4000


def _s(value: Any) -> str:
    """转字符串并去空白（None → ""）。"""
    return "" if value is None else str(value).strip()


def _id(value: Any) -> str:
    """QQ/群号：把 0 / "0" / None 统一成空串（SnowLuma 用 0 表示未知）。"""
    text = _s(value)
    return "" if text in ("0", "None", "null") else text


def _truthy(value: Any) -> bool:
    """兼容 bool / 0 / 1 / "true" / "false" 的布尔判断。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return _s(value).lower() in ("1", "true", "yes", "y", "on")


def _int_or_none(value: Any) -> int | None:
    try:
        return int(_s(value))
    except (TypeError, ValueError):
        return None


def parse_snowluma_seq(flag: str) -> str:
    """取 SnowLuma flag（slreq:1:seq:gid:eventType:filtered）里的 request seq。"""
    parts = _s(flag).split(":")
    if len(parts) != 6 or parts[0] != "slreq" or parts[1] != "1":
        return ""
    return parts[2] if parts[2].isdigit() else ""


def parse_snowluma_flag(flag: str) -> int | None:
    """解析 SnowLuma 规范 flag（slreq:1:seq:gid:eventType:filtered），返回 eventType。

    两代 SnowLuma 的 eventType 语义**相反**（2026-12-21 线上实证）：
      · ≤2.4.0：加群申请=2、邀请 bot 自己=10、成员邀请他人=22
      · ≥2.4.1：加群申请=1、邀请 bot 自己=2（需配合 target_uin=bot 判断）、成员邀请他人=22
    判定见 classify_group_event / _from_snowluma_item，不要直接用 eventType 下结论。
    """
    parts = _s(flag).split(":")
    if len(parts) != 6 or parts[0] != "slreq" or parts[1] != "1":
        return None
    return _int_or_none(parts[4])

def classify_group_event(data: dict, self_id: str = "") -> tuple[str, str, str]:
    """判定群请求，返回 `(kind, 可审批对象, 邀请人)`。

    SnowLuma 把"邀请 bot 自己"和"群成员邀请他人、待管理员审批"都下发成
    `sub_type=invite`，但两者字段语义相反：

    - 邀请 bot 自己：`invited_id` 是 bot 自己（新 SnowLuma eventType=2；旧版 eventType=10 / 旧 flag）；
    - 群成员邀请他人：`user_id` 是邀请人，`invited_id` 才是申请人（eventType=22，新旧一致）。

    `eventType=2` 在两代 SnowLuma 上含义相反（旧=加群申请、新=邀请自己），
    所以先看 `invited_id` 是否是别人：是别人 → 加群申请；否则才按 eventType 判。
    """
    sub_type = _s(data.get("sub_type")) or "add"
    uid = _id(data.get("user_id"))
    if sub_type != "invite":
        return KIND_GROUP_JOIN, uid, ""

    invited = _id(data.get("invited_id"))
    event_type = parse_snowluma_flag(data.get("flag"))
    if event_type == 10:
        # 旧版 SnowLuma 的"被邀请/邀请 bot 自己"
        return KIND_GROUP_INVITE, uid, uid
    if event_type == 22:
        return KIND_GROUP_JOIN, invited, uid
    if invited and self_id and invited != str(self_id):
        return KIND_GROUP_JOIN, invited, uid
    if event_type == 2:
        return KIND_GROUP_INVITE, uid, uid
    return KIND_GROUP_INVITE, uid, uid


@dataclass
class QQRequest:
    """一条待处理请求（归一化后）。"""

    adapter: str
    kind: str
    flag: str = ""
    user_id: str = ""
    user_name: str = ""
    inviter_id: str = ""
    inviter_name: str = ""
    group_id: str = ""
    group_name: str = ""
    comment: str = ""
    ts: int = 0
    source: str = "event"          # event | poll
    checked: bool = False
    extra: dict = field(default_factory=dict)

    @property
    def key(self) -> str:
        """去重键：有 flag 用 flag，否则用主体三元组兜底。"""
        if self.flag:
            return f"{self.adapter}|{self.kind}|{self.flag}"
        return (
            f"{self.adapter}|{self.kind}|{self.user_id}|"
            f"{self.group_id}|{self.ts // 60}"
        )

    @property
    def label(self) -> str:
        return KIND_LABELS.get(self.kind, self.kind)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "QQRequest":
        known = {f for f in cls.__dataclass_fields__ if f != "key"}
        payload = {k: v for k, v in (data or {}).items() if k in known}
        payload.setdefault("adapter", "")
        payload.setdefault("kind", KIND_FRIEND)
        # 类型归一化：坏缓存（数字字符串 / None / 非 dict）不能把加载流程打崩
        for key in ("adapter", "kind", "flag", "user_id", "user_name", "inviter_id",
                    "inviter_name", "group_id", "group_name", "comment", "source"):
            if key in payload:
                val = payload.get(key)
                payload[key] = "" if val is None else str(val)
        if "ts" in payload:
            try:
                payload["ts"] = int(float(payload["ts"] or 0))
            except (TypeError, ValueError):
                payload["ts"] = 0
        if "checked" in payload:
            payload["checked"] = _truthy(payload["checked"])
        if not isinstance(payload.get("extra"), dict):
            payload["extra"] = {}
        return cls(**payload)


# ==================== 事件归一化 ====================


def normalize_event(
    data: dict, adapter: str, self_id: str = "", *, now: int | None = None
) -> list[QQRequest]:
    """把 `post_type=request` 事件归一化为 QQRequest 列表（最多 1 条）。"""
    if not isinstance(data, dict) or data.get("post_type") != "request":
        return []
    if now is not None:
        ts = int(now)
    else:
        try:
            ts = int(data.get("time") or time.time())
        except (TypeError, ValueError):
            ts = int(time.time())
    request_type = _s(data.get("request_type"))
    flag = _s(data.get("flag"))
    comment = _s(data.get("comment"))

    if request_type == "friend":
        uid = _s(data.get("user_id"))
        if not uid or uid == "0":
            return []
        return [QQRequest(
            adapter=adapter, kind=KIND_FRIEND, flag=flag,
            user_id=uid, comment=comment, ts=ts, source="event",
            extra={"sub_type": _s(data.get("sub_type"))},
        )]

    if request_type == "group":
        gid = _id(data.get("group_id"))
        if not gid:
            return []
        sub_type = _s(data.get("sub_type")) or "add"
        kind, uid, inviter = classify_group_event(data, self_id)
        # LLOneBot 的"成员邀请他人"会以 add 事件下发，并带 invitor_id；
        # 有就展示邀请人，没有不影响审批。
        if kind == KIND_GROUP_JOIN and not inviter:
            inviter = _id(data.get("invitor_id"))
        # 邀请自己时，若协议端把 user_id 给成了自己，视为未知，避免把 bot
        # 显示成邀请人；申请人（join）不会等于自己。
        if kind == KIND_GROUP_INVITE and self_id and uid == str(self_id):
            uid = ""
            inviter = ""
        return [QQRequest(
            adapter=adapter, kind=kind, flag=flag, user_id=uid,
            inviter_id=inviter,
            group_id=gid, comment=comment, ts=ts, source="event",
            extra={
                "sub_type": sub_type,
                "invited_id": _s(data.get("invited_id")),
            },
        )]

    return []


def _from_snowluma_item(item: dict, adapter: str, self_id: str, ts: int) -> QQRequest | None:
    """SnowLuma 统一数组里的一条（1.14 / 2.x 字段一致）。

    flag 的 eventType 语义在两代 SnowLuma 上相反（2026-12-21 线上实证 + 源码核对）：
      · ≤2.4.0：0x10C0 字段 2（wire 操作类型）被当成通知类型再映射一次
        → 加群申请=2、邀请 bot 自己=10、成员邀请他人=22
      · ≥2.4.1：wire 值直接当 eventType
        → 加群申请=1、邀请 bot 自己=2（target_uin=bot）、成员邀请他人=22
    所以 eventType=2 不能一律当"邀请 bot 自己"：有 target_uin 时以它和 self_id 比对为准；
    没有 target 字段（旧版列表）按旧语义视为加群申请。
    """
    requester = _id(item.get("requester_uin"))
    invitor = _id(item.get("invitor_uin"))
    target = _id(item.get("target_uin"))
    gid = _id(item.get("group_id"))
    flag = _s(item.get("flag")) or _s(item.get("request_id"))
    if not gid:
        return None

    event_type = parse_snowluma_flag(flag)
    requester_name = _s(item.get("requester_nick"))
    invitor_name = _s(item.get("invitor_nick"))
    target_name = _s(item.get("target_nick"))

    if event_type == 22:
        # 群成员邀请他人、待管理员审批：requester 才是申请人
        kind, uid, inviter = KIND_GROUP_JOIN, requester or target, invitor
        name, iname = requester_name or target_name, invitor_name
    elif event_type == 10:
        # 旧 SnowLuma 的"被邀请/邀请 bot 自己"
        kind = KIND_GROUP_INVITE
        uid = inviter = invitor or requester
        name, iname = invitor_name or requester_name, invitor_name
    elif event_type == 2 and target and self_id and target == str(self_id):
        # 新 SnowLuma：eventType=2 且 target 是 bot → 邀请 bot 自己
        kind = KIND_GROUP_INVITE
        uid = inviter = invitor or requester
        name, iname = invitor_name or requester_name, invitor_name
    elif event_type in (1, 2):
        # 新 SnowLuma 普通加群（1）/ 旧 SnowLuma 加群（2，旧列表没有 target 字段）
        kind = KIND_GROUP_JOIN
        uid = target or requester or invitor
        inviter = invitor if (invitor and invitor != uid) else ""
        name = target_name or requester_name or invitor_name
        iname = invitor_name if inviter else ""
    else:
        # 旧 flag / 无法解码：邀请的"申请人"就是邀请人本人
        is_invite = bool(invitor) and requester == invitor
        if is_invite:
            kind = KIND_GROUP_INVITE
            uid = inviter = invitor or requester
            name, iname = invitor_name, invitor_name
        else:
            kind = KIND_GROUP_JOIN
            uid = requester
            inviter = invitor if (invitor and invitor != requester) else ""
            name = requester_name
            iname = invitor_name if inviter else ""

    if kind == KIND_GROUP_INVITE and self_id and uid == str(self_id):
        uid = ""
        name = ""
        inviter = ""
        iname = ""
    return QQRequest(
        adapter=adapter,
        kind=kind,
        flag=flag,
        user_id=uid,
        user_name=name,
        inviter_id=inviter,
        inviter_name=iname,
        group_id=gid,
        group_name=_s(item.get("group_name")),
        comment=_s(item.get("message")),
        ts=ts,
        source="poll",
        checked=_truthy(item.get("checked")),
    )


def _from_napcat_like(
    item: dict, adapter: str, self_id: str, ts: int, *, kind: str
) -> QQRequest | None:
    """NapCat / LLOneBot 的 `{join_requests, invited_requests}` 一条。"""
    gid = _id(item.get("group_id"))
    flag = _s(item.get("flag")) or _s(item.get("request_id"))
    if not gid or gid == "0":
        return None

    if kind == KIND_GROUP_JOIN:
        # NapCat 没有 requester_uin，申请人 QQ 在 invitor_uin（user1，名字起错）；
        # LLOneBot 两者都有，优先 requester_uin，并额外带 invitor_id（真正的邀请人）。
        uid = _id(item.get("requester_uin")) or _id(item.get("invitor_uin"))
        name = _s(item.get("requester_nick")) or _s(item.get("invitor_nick"))
        inviter = _id(item.get("invitor_id"))
        iname = _s(item.get("invitor_nick")) if inviter else ""
    else:
        # 邀请：invitor_uin 在 NapCat/LLOneBot 取的是 user1（= 自己，错的）；
        # 真正的邀请人是 actor（user2）。事件路径不经过这里。
        uid = _id(item.get("invitor_uin"))
        name = _s(item.get("invitor_nick"))
        if self_id and uid == str(self_id):
            uid = ""
            name = ""
        if not uid:
            actor = _id(item.get("actor"))
            if actor and not (self_id and actor == str(self_id)):
                uid = actor
                name = ""
        inviter = uid
        iname = name

    return QQRequest(
        adapter=adapter,
        kind=kind,
        flag=flag,
        user_id=uid,
        user_name=name,
        inviter_id=inviter,
        inviter_name=iname,
        group_id=gid,
        group_name=_s(item.get("group_name")),
        comment=_s(item.get("message")),
        ts=ts,
        source="poll",
        checked=_truthy(item.get("checked")),
    )


def normalize_system_msg(
    payload: Any, adapter: str, self_id: str = "", *, now: int | None = None
) -> list[QQRequest]:
    """归一化 `get_group_system_msg` 的两种返回形状。

    - NapCat / LLOneBot：`{invited_requests: [...], join_requests: [...]}`
    - SnowLuma：`[{...}, ...]`（add + invite 混排）

    `send_action` 的完整响应（含 `{status, retcode, data}`）也接受。
    """
    ts = int(now if now is not None else time.time())
    data = payload
    if isinstance(data, dict) and "data" in data:
        data = data.get("data")

    out: list[QQRequest] = []
    if isinstance(data, dict):
        for item in data.get("join_requests") or []:
            if isinstance(item, dict):
                req = _from_napcat_like(item, adapter, self_id, ts, kind=KIND_GROUP_JOIN)
                if req:
                    out.append(req)
        invited = data.get("invited_requests") or data.get("InvitedRequest") or []
        for item in invited:
            if isinstance(item, dict):
                req = _from_napcat_like(item, adapter, self_id, ts, kind=KIND_GROUP_INVITE)
                if req:
                    out.append(req)
        return out

    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                req = _from_snowluma_item(item, adapter, self_id, ts)
                if req:
                    out.append(req)
    return out


def fill_from_ignored_notifies(requests: list["QQRequest"], rows: Any) -> int:
    """用 `get_group_ignored_notifies` 的行补全加群申请的申请人 QQ（旧版 SnowLuma ≤2.4.0）。

    旧版 SnowLuma（如 1.14.20）的 `get_group_system_msg` 对加群申请取了 invitor 字段当
    requester（直申时为 0）且**不输出** target 字段 → 列表行没有申请人 QQ；
    同版本的 `get_group_ignored_notifies` 把 targetUin 直接输出成 `requester_uin`
    （仅覆盖「被过滤收件箱」），可用来补全。按 flag 匹配；返回补全条数。
    """
    if not isinstance(rows, list):
        return 0
    by_flag: dict[str, dict] = {}
    for r in rows:
        if isinstance(r, dict):
            flag = _s(r.get("flag"))
            if flag:
                by_flag[flag] = r
    filled = 0
    for req in requests:
        if req.kind != KIND_GROUP_JOIN or req.user_id:
            continue
        r = by_flag.get(req.flag)
        if not r:
            continue
        uid = _id(r.get("requester_uin"))
        if not uid:
            continue
        req.user_id = uid
        if not req.user_name:
            req.user_name = _s(r.get("requester_nick"))
        if not req.comment:
            req.comment = _s(r.get("message"))
        filled += 1
    return filled


# ==================== 缓存 / 去重 / 持久化 ====================


class RequestCenter:
    """待处理请求的内存缓存 + 去重 + 轻量持久化。"""

    def __init__(
        self,
        data_dir: str | os.PathLike,
        *,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        dedupe_seconds: int = DEFAULT_DEDUPE_SECONDS,
        max_pending: int = MAX_PENDING,
    ) -> None:
        self._path = Path(data_dir) / "requests.json"
        self._ttl = max(3600, int(ttl_seconds))
        self._dedupe = max(30, int(dedupe_seconds))
        self._max_pending = max(20, int(max_pending))
        self._pending: dict[str, QQRequest] = {}
        self._seen: dict[str, float] = {}
        self._lock = asyncio.Lock()

    # ---------- 生命周期 ----------

    async def start(self) -> None:
        """载入磁盘缓存；坏文件只告警，不影响启动。"""
        try:
            if not self._path.exists():
                return
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception as e:
            logger.warning(f"[QQ增强2] 请求缓存读取失败（已忽略）: {e}")
            return
        if not isinstance(raw, dict):
            logger.warning("[QQ增强2] 请求缓存格式异常（非对象），已忽略")
            return
        now = time.time()
        pending_raw = raw.get("pending")
        for item in pending_raw if isinstance(pending_raw, list) else []:
            try:
                req = QQRequest.from_dict(item)
            except Exception:
                continue
            if now - req.ts <= self._ttl:
                self._pending[req.key] = req
        seen_raw = raw.get("seen")
        for key, ts in (seen_raw.items() if isinstance(seen_raw, dict) else []):
            try:
                ts_f = float(ts)
            except (TypeError, ValueError):
                continue
            if now - ts_f <= self._ttl:
                self._seen[str(key)] = ts_f

        # 1.3.4 迁移：旧版把 SnowLuma eventType=22（群成员邀请他人、待管理员
        # 审批）误判成 group_invite，缓存里的 user_id 是邀请人。清掉这类条目，
        # 让下一轮轮询按 group_join 重新入库（申请人、邀请人都正确）。
        # 1.3.6 迁移：旧版还把 SnowLuma ≤2.4.0 的 eventType=2（真·加群申请，
        # 被二次映射的值）当成 group_invite。同样清掉，下一轮按新规则会入 group_join。
        removed = 0
        for key, req in list(self._pending.items()):
            if (req.kind == KIND_GROUP_INVITE
                    and parse_snowluma_flag(req.flag) in (22, 2)):
                self._pending.pop(key, None)
                removed += 1
        for key in list(self._seen):
            parts = str(key).split("|")
            if (len(parts) >= 3 and parts[1] == KIND_GROUP_INVITE
                    and parse_snowluma_flag(parts[2]) in (22, 2)):
                self._seen.pop(key, None)
                removed += 1
        if removed:
            logger.info(
                f"[QQ增强2] 请求缓存迁移: 清理 {removed} 条旧的群邀请误判条目"
            )
        logger.info(
            f"[QQ增强2] 请求缓存已载入: {len(self._pending)} 条待处理 / "
            f"{len(self._seen)} 条去重记录"
        )

    async def stop(self) -> None:
        await self.save()

    async def save(self) -> None:
        """原子写盘（tmp + os.replace），失败只告警。"""
        async with self._lock:
            self._prune_locked()
            payload = {
                "pending": [r.to_dict() for r in self._pending.values()],
                "seen": self._seen,
            }
            tmp = self._path.with_name(
                f"{self._path.name}.tmp.{os.getpid()}"
            )
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                tmp.write_text(
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    encoding="utf-8",
                )
                os.replace(tmp, self._path)
            except Exception as e:
                logger.warning(f"[QQ增强2] 请求缓存写入失败: {e}")
                try:
                    tmp.unlink(missing_ok=True)
                except Exception:
                    pass

    def _prune_locked(self) -> None:
        now = time.time()
        if len(self._seen) > MAX_SEEN:
            keep = sorted(self._seen.items(), key=lambda kv: kv[1], reverse=True)[:MAX_SEEN]
            self._seen = dict(keep)
        cutoff = now - self._ttl
        self._seen = {k: v for k, v in self._seen.items() if v >= cutoff}

    # ---------- 写入 ----------

    def ingest(self, requests: Iterable[QQRequest]) -> list[QQRequest]:
        """写入新请求，返回"首次见到"的条目（需要通知的）。

        已 pending 的 key 永不重复；处理过的 flag 在 TTL 内也不会再提醒。
        """
        now = time.time()
        fresh: list[QQRequest] = []
        for req in requests:
            if not req.adapter or not req.kind:
                continue
            key = req.key
            # SnowLuma 升级前后同一请求的 flag 会变（eventType 段 2 → 1），但 seq 不变：
            # 按 (adapter, kind, seq) 认作同一条，把旧条目迁过来而不是并列两条 / 重复通知。
            seq = parse_snowluma_seq(req.flag)
            migrated = False
            if seq:
                for k, old in list(self._pending.items()):
                    if (k == key or old.adapter != req.adapter
                            or old.kind != req.kind
                            or parse_snowluma_seq(old.flag) != seq):
                        continue
                    for name in ("user_id", "user_name", "inviter_id", "inviter_name",
                                 "group_id", "group_name", "comment"):
                        if not getattr(req, name) and getattr(old, name):
                            setattr(req, name, getattr(old, name))
                    self._pending.pop(k, None)
                    self._seen.pop(k, None)
                    migrated = True
                    break
            if migrated:
                self._pending[key] = req
                self._seen[key] = now
                continue
            if key in self._pending:
                # 已有更新（例如轮询补全了昵称/群名），就地合并但不重复通知
                old = self._pending[key]
                if not old.user_id and req.user_id:
                    old.user_id = req.user_id
                if not old.user_name and req.user_name:
                    old.user_name = req.user_name
                if not old.inviter_id and req.inviter_id:
                    old.inviter_id = req.inviter_id
                if not old.inviter_name and req.inviter_name:
                    old.inviter_name = req.inviter_name
                if not old.group_name and req.group_name:
                    old.group_name = req.group_name
                if not old.comment and req.comment:
                    old.comment = req.comment
                continue
            seen_at = self._seen.get(key)
            if seen_at is not None and now - seen_at < self._ttl:
                continue
            self._pending[key] = req
            self._seen[key] = now
            fresh.append(req)

        if len(self._pending) > self._max_pending:
            # 丢弃最旧的，避免长期运行无限增长
            ordered = sorted(self._pending.values(), key=lambda r: r.ts)
            for req in ordered[: len(self._pending) - self._max_pending]:
                self._pending.pop(req.key, None)
        return fresh

    def remove(self, req: QQRequest | str) -> None:
        key = req if isinstance(req, str) else req.key
        self._pending.pop(key, None)

    def sync_poll(self, adapter: str, items: Iterable[QQRequest]) -> list[QQRequest]:
        """轮询结果入库：已处理（checked）的移出待处理，新条目返回。"""
        fresh: list[QQRequest] = []
        for item in items:
            if item.checked:
                self.remove(item.key)
                continue
            fresh.extend(self.ingest([item]))
        return fresh

    # ---------- 查询 ----------

    def pending(
        self, adapter: str | None = None, kinds: set[str] | None = None
    ) -> list[QQRequest]:
        items = list(self._pending.values())
        if adapter:
            items = [r for r in items if r.adapter == adapter]
        if kinds:
            items = [r for r in items if r.kind in kinds]
        return sorted(items, key=lambda r: r.ts, reverse=True)

    def summary(self, adapter: str) -> dict[str, int]:
        counts = {KIND_FRIEND: 0, KIND_GROUP_JOIN: 0, KIND_GROUP_INVITE: 0}
        for req in self._pending.values():
            if req.adapter == adapter and req.kind in counts:
                counts[req.kind] += 1
        return counts

    def find(
        self,
        adapter: str,
        kind: str,
        *,
        user_id: str = "",
        group_id: str = "",
        flag: str = "",
    ) -> QQRequest | None:
        """按 flag 精确找，或按 kind + user_id (+ group_id) 找最新一条。"""
        if flag:
            return self._pending.get(f"{adapter}|{kind}|{flag}")
        candidates = [
            r for r in self._pending.values()
            if r.adapter == adapter and r.kind == kind
            and (not user_id or r.user_id == str(user_id))
            and (not group_id or r.group_id == str(group_id))
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda r: r.ts)

    def get(self, key: str) -> QQRequest | None:
        return self._pending.get(key)
