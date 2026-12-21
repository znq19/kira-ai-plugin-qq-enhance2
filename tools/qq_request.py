"""qq_request 工具：一个工具承担"申请 + 关系管理"。

动作：
- `list`          查看待处理的好友申请 / 加群申请 / 群邀请
- `approve`       通过（kind + user_id；群申请可加 group_id）
- `reject`        拒绝（reason 可选）
- `delete_friend` 删除好友（block 可选）
- `leave_group`   主动退群（不含解散）
- `ask_owner`     私聊主人询问（AI 拿不准时才调用）

设计要点：
1. **不让模型背 flag**：审批按 `kind + user_id (+ group_id)` 从缓存解析，
   比让模型复制 SnowLuma 的 `slreq:...` 稳得多。
2. **协议差异集中处理**：SnowLuma 的 `set_group_add_request` 需要显式
   `sub_type`；NapCat 的 `delete_friend` 用 `temp_block/temp_both_del`；
   SnowLuma 用 `block`；LLOneBot 只认 `user_id`。
3. **明确失败原因**：协议端返回 `{valid:false}`（NapCat 删好友）也要当失败。
4. **auto 闸门**：`request_auto_handle=false` 时，只有主人会话/主人 QQ 能触发
   变更类动作；否则提示先 `ask_owner`。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from core.chat.message_elements import Text
from core.chat.message_utils import KiraMessageBatchEvent
from core.utils.tool_utils import BaseTool
from core.plugin import PluginContext, logger

from ._bridge import load as _load_core

_rc = _load_core("request_center")
if _rc is None:  # 插件包加载失败：给出明确错误，而不是静默少一个工具
    raise ImportError("qq_core.request_center 不可用（tools/_bridge 解析失败）")

KIND_FRIEND = _rc.KIND_FRIEND
KIND_GROUP_INVITE = _rc.KIND_GROUP_INVITE
KIND_GROUP_JOIN = _rc.KIND_GROUP_JOIN
QQRequest = _rc.QQRequest

_KINDS = (KIND_FRIEND, KIND_GROUP_JOIN, KIND_GROUP_INVITE)
_MUTATING = {"approve", "reject", "delete_friend", "leave_group"}




def _ago(ts: int, *, now: float | None = None) -> str:
    """把时间戳变成"x 分钟前"这类短文本。"""
    now = time.time() if now is None else now
    delta = max(0, int(now - (ts or 0)))
    if delta < 60:
        return "刚刚"
    if delta < 3600:
        return f"{delta // 60} 分钟前"
    if delta < 86400:
        return f"{delta // 3600} 小时前"
    return f"{delta // 86400} 天前"


_fmt_mod = _load_core("fmt")
if _fmt_mod is not None and hasattr(_fmt_mod, "safe_bool"):
    _as_bool = _fmt_mod.safe_bool
else:  # 极端情况：fmt 不可用时的最小兜底
    def _as_bool(value: Any, default: bool = False) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        text = str(value if value is not None else "").strip().lower()
        if text in ("true", "1", "yes", "y", "on"):
            return True
        if text in ("false", "0", "no", "n", "off"):
            return False
        return default


class QQRequestTool(BaseTool):
    """QQ 申请与关系管理（单工具，多动作）。"""

    name = "qq_request"
    description = (
        "QQ 申请与关系管理：list 查看待处理；approve/reject 处理申请（kind + "
        "user_id，群申请可加 group_id）；delete_friend 删好友；leave_group 退群；"
        "ask_owner 私聊主人询问。拿不准先问主人。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "list", "approve", "reject",
                    "delete_friend", "leave_group", "ask_owner",
                ],
                "description": "要执行的动作",
            },
            "kind": {
                "type": "string",
                "enum": ["friend", "group_join", "group_invite", "all"],
                "description": "申请类型；list 默认 all",
                "default": "all",
            },
            "user_id": {
                "type": "string",
                "description": "申请人/好友的 QQ 号",
            },
            "group_id": {
                "type": "string",
                "description": "群号（加群申请/群邀请/退群时用）",
            },
            "flag": {
                "type": "string",
                "description": "仅当通知明确给出 request_flag 且缺少 QQ 号时使用；普通审批不要填",
            },
            "reason": {
                "type": "string",
                "description": "拒绝理由（可选）",
            },
            "remark": {
                "type": "string",
                "description": "通过好友时设置的备注（部分协议端支持）",
            },
            "block": {
                "type": "boolean",
                "description": "删除好友时是否拉黑",
                "default": False,
            },
            "question": {
                "type": "string",
                "description": "ask_owner 时要问主人的内容（请把申请信息写进去）",
            },
            "targets": {
                "type": "string",
                "description": "ask_owner 的目标：auto（默认）/ all / QQ号[,QQ号]",
                "default": "auto",
            },
        },
        "required": ["action"],
    }

    def __init__(
        self,
        *,
        ctx: PluginContext,
        adapter: Any,
        self_id: str,
        center: Any,
        host: Any,
    ) -> None:
        super().__init__(ctx=ctx)
        self.adapter = adapter
        self.self_id = str(self_id or "")
        self.center = center
        self.host = host
        self.adapter_name = str(
            getattr(adapter, "name", "")
            or getattr(getattr(adapter, "info", None), "name", "")
            or getattr(adapter, "adapter_id", "")
            or ""
        )

    # ==================== 入口 ====================

    async def execute(
        self,
        event: KiraMessageBatchEvent,
        action: str = "list",
        kind: str = "all",
        user_id: str = "",
        group_id: str = "",
        flag: str = "",
        reason: str = "",
        remark: str = "",
        block: bool = False,
        question: str = "",
        targets: str = "auto",
        **_: Any,
    ) -> str:
        action = str(action or "list").strip().lower()
        kind = str(kind or "all").strip().lower()
        user_id = str(user_id or "").strip()
        group_id = str(group_id or "").strip()
        flag = str(flag or "").strip()
        block = _as_bool(block)

        if not self.adapter:
            return "❌ QQ 适配器未就绪，请稍后再试。"

        # auto 闸门：只拦"改状态"的动作；list / ask_owner 不受限
        if action in _MUTATING and not getattr(self.host, "auto_handle", True):
            try:
                if not self.host.caller_is_owner(event):
                    return (
                        "❌ 当前是「先问主人」模式：请先 "
                        "`action=ask_owner` 询问主人，得到答复后再处理。"
                    )
            except Exception:
                pass

        try:
            if action == "list":
                return self._do_list(kind)
            if action in ("approve", "reject"):
                return await self._do_review(
                    event, action, kind, user_id, group_id, reason, remark, flag,
                )
            if action == "delete_friend":
                return await self._do_delete_friend(user_id, block)
            if action == "leave_group":
                return await self._do_leave_group(group_id)
            if action == "ask_owner":
                return await self._do_ask_owner(question, targets, event)
            return f"❌ 未知 action：{action}"
        except asyncio.TimeoutError:
            return "❌ 协议端响应超时（8 秒），请稍后重试。"
        except Exception as e:
            logger.warning(f"[QQ增强2] qq_request 执行失败: {type(e).__name__}: {e}")
            return f"❌ 操作失败：{type(e).__name__}: {e}"

    # ==================== list ====================

    def _do_list(self, kind: str) -> str:
        if kind == "all":
            kinds = {k for k in _KINDS if self.host.kind_enabled(k)}
        elif kind in _KINDS:
            if not self.host.kind_enabled(kind):
                return f"❌ 未开启「{kind}」处理开关。"
            kinds = {kind}
        else:
            return "❌ kind 只能是 friend / group_join / group_invite / all。"

        reqs = self.center.pending(self.adapter_name, kinds)
        if not reqs:
            return "当前没有待处理的申请。"

        lines = [f"待处理 {len(reqs)} 条："]
        for idx, req in enumerate(reqs[:10], 1):
            lines.append(self._format_item(idx, req))
        if len(reqs) > 10:
            lines.append(f"……还有 {len(reqs) - 10} 条，处理完再看。")
        lines.append("处理：action=approve/reject + kind + user_id（群申请可加 group_id）。")
        return "\n".join(lines)

    def _format_item(self, idx: int, req: QQRequest) -> str:
        who = req.user_name or "昵称未知"
        uid = req.user_id or "QQ未知"
        comment = str(req.comment or "").replace("\n", " ").strip()
        if len(comment) > 60:
            comment = comment[:57] + "…"
        tail = f"「{comment}」" if comment else "（无验证消息）"

        if req.kind == KIND_FRIEND:
            head = f"{idx}. [好友] {who}({uid})"
        elif req.kind == KIND_GROUP_JOIN:
            gname = req.group_name or "群名未知"
            head = f"{idx}. [加群] 群「{gname}」({req.group_id}) ← {who}({uid})"
            if req.inviter_id and req.inviter_id != req.user_id:
                iwho = req.inviter_name or "昵称未知"
                head += f"（邀请人 {iwho}({req.inviter_id})）"
        else:
            gname = req.group_name or "群名未知"
            head = f"{idx}. [邀请] 群「{gname}」({req.group_id}) ← {who}({uid})"
        return f"{head} {tail}（{_ago(req.ts)}）"

    # ==================== approve / reject ====================

    async def _do_review(
        self, event: KiraMessageBatchEvent, action: str, kind: str,
        user_id: str, group_id: str, reason: str, remark: str,
        flag: str = "",
    ) -> str:
        if kind not in _KINDS:
            return "❌ kind 必须是 friend / group_join / group_invite。"
        if not self.host.kind_enabled(kind):
            return f"❌ 未开启「{kind}」处理开关。"
        if not user_id and not group_id and not flag:
            return "❌ 请提供 user_id（群申请可再带 group_id）。"

        req = self.center.find(
            self.adapter_name, kind, user_id=user_id, group_id=group_id,
            flag=flag,
        )
        if req is None:
            return "没有找到对应的待处理申请（可能已被处理或已过期）。"
        if not req.flag:
            return "❌ 这条申请缺少协议端 flag，无法处理。"

        approve = action == "approve"
        old_key = req.key
        if kind == KIND_FRIEND:
            params: dict[str, Any] = {"flag": req.flag, "approve": approve}
            protocol = await self.host.protocol_name(self.adapter_name)
            if approve and remark and protocol in ("napcat", "llonebot"):
                params["remark"] = str(remark)
            await self._call("set_friend_add_request", params)
        else:
            params = {
                "flag": req.flag,
                "sub_type": "invite" if kind == KIND_GROUP_INVITE else "add",
                "approve": approve,
                "reason": str(reason or ""),
            }
            try:
                await self._call("set_group_add_request", params)
            except Exception:
                # 旧 flag 可能已被"重新提交"顶掉：刷新一次收件箱，找同一申请人最新 flag 重试一次
                newer = await self._refresh_flag_after_failure(kind, req, group_id)
                if not newer or newer == req.flag:
                    raise
                logger.info(
                    f"[QQ增强2] 群申请审批失败，改用最新 flag 重试：{req.flag} -> {newer}"
                )
                req.flag = newer
                params["flag"] = newer
                await self._call("set_group_add_request", params)

        self.center.remove(old_key)
        if req.key != old_key:
            # 重试用的是刷新出来的新条目，也要移出待处理
            self.center.remove(req.key)
        if approve:
            try:
                self.host.remember_receipt(req, event)
            except Exception:
                pass

        who = req.user_name or "昵称未知"
        verb = "已通过" if approve else "已拒绝"
        if req.kind == KIND_FRIEND:
            target = f"{who}({req.user_id}) 的好友申请"
        elif req.kind == KIND_GROUP_JOIN:
            target = (
                f"{who}({req.user_id}) 加入群"
                f"「{req.group_name or req.group_id}」的申请"
            )
            if req.inviter_id and req.inviter_id != req.user_id:
                iwho = req.inviter_name or "昵称未知"
                target += f"（邀请人 {iwho}({req.inviter_id})）"
        else:
            target = (
                f"加入群「{req.group_name or req.group_id}」的邀请"
                f"（邀请人 {who}({req.user_id})）"
            )
        return f"✅ {verb}：{target}。"

    async def _refresh_flag_after_failure(self, kind: str, req: Any,
                                          group_id: str = "") -> str:
        """审批失败后刷新请求缓存，按 (kind, user_id, group_id) 找最新 flag。"""
        try:
            scanner = getattr(self.host, "_scan_group_requests", None)
            if callable(scanner):
                await scanner(silent=True)
        except Exception as e:
            logger.debug(f"[QQ增强2] 刷新群申请失败: {e}")
        uid = str(getattr(req, "user_id", "") or "")
        gid = str(getattr(req, "group_id", "") or group_id or "")
        if not uid:
            return ""
        try:
            fresh = self.center.find(self.adapter_name, kind, user_id=uid, group_id=gid)
        except Exception:
            fresh = None
        if fresh is not None and getattr(fresh, "flag", "") and fresh.flag != req.flag:
            return str(fresh.flag)
        return ""

    # ==================== 删好友 / 退群 ====================

    async def _do_delete_friend(self, user_id: str, block: bool) -> str:
        if not self.host.kind_enabled("delete_friend"):
            return "❌ 未开启「删除好友」开关。"
        if not user_id:
            return "❌ 请提供 user_id。"
        protocol = await self.host.protocol_name(self.adapter_name)
        params: dict[str, Any] = {"user_id": user_id}
        if protocol == "napcat":
            params["temp_block"] = bool(block)
            params["temp_both_del"] = False
        elif protocol == "snowluma":
            params["block"] = bool(block)
        data = await self._call("delete_friend", params)
        if isinstance(data, dict) and data.get("valid") is False:
            return f"❌ 删除失败：{data.get('message') or '协议端拒绝'}"
        blocked = block and protocol in ("napcat", "snowluma")
        return f"✅ 已删除好友 {user_id}。" + ("（已拉黑）" if blocked else "")

    async def _do_leave_group(self, group_id: str) -> str:
        if not self.host.kind_enabled("leave_group"):
            return "❌ 未开启「主动退群」开关。"
        if not group_id:
            return "❌ 请提供 group_id。"
        await self._call("set_group_leave", {"group_id": group_id})
        return f"✅ 已退出群 {group_id}。"

    # ==================== ask_owner ====================

    async def _do_ask_owner(
        self, question: str, targets: str, event: KiraMessageBatchEvent,
    ) -> str:
        if not getattr(self.host, "ask_owner_enabled", True):
            return "❌ 未开启「询问主人」开关。"
        question = str(question or "").strip()
        if not question:
            return "❌ 请提供 question（把申请信息一并写进去）。"
        sids = self.host.pick_owner_sids(targets, self.adapter_name)
        if not sids:
            return "❌ 未配置主人会话（request_owner_sessions），无法询问。"

        origin = str(getattr(event, "sid", "") or "")
        text = f"【QQ请求询问】{question}"
        if origin:
            text += f"\n（来自会话 {origin}）"

        # 延迟导入：stub 环境（无框架）没有 MessageChain，不能影响模块加载
        from core.chat.message_utils import MessageChain

        sent, failed = 0, []
        for sid in sids:
            try:
                await self.ctx.send_message_chain(
                    sid, MessageChain([Text(text)]),
                )
                sent += 1
            except Exception as e:
                failed.append(f"{sid}: {type(e).__name__}")
                logger.debug(f"[QQ增强2] ask_owner 发送失败 {sid}: {e}")

        if sent == 0:
            return "❌ 主人会话发送失败：" + "；".join(failed[:3])
        msg = f"✅ 已询问 {sent} 个主人会话。"
        if failed:
            msg += f"（{len(failed)} 个失败）"
        return msg

    # ==================== 协议调用 ====================

    async def _call(self, action: str, params: dict, timeout: float = 8.0) -> Any:
        bot = getattr(self.adapter, "bot", None)
        if bot is None:
            raise RuntimeError("适配器未连接")
        resp = await asyncio.wait_for(bot.send_action(action, params), timeout=timeout)
        if not isinstance(resp, dict):
            return resp

        status = str(resp.get("status") or "").strip().lower()
        retcode = resp.get("retcode")
        if status and status not in ("ok", "async", "accepted"):
            detail = resp.get("message") or resp.get("wording") or resp.get("msg") or ""
            raise RuntimeError(f"{status} {detail}".strip())
        if isinstance(retcode, int) and retcode not in (0,):
            detail = resp.get("message") or resp.get("wording") or resp.get("msg") or ""
            raise RuntimeError(f"retcode={retcode} {detail}".strip())
        return resp.get("data")
