"""qq_request 工具单测：列表 / 审批 / 删好友 / 退群 / 询问主人 / auto 闸门。"""

import asyncio
import sys

import pytest
from pathlib import Path

ROOT = Path(__file__).parent.parent
KIRAAI = Path("/var/minis/workspace/qq_enhance2_design/kiraai_latest")
if (KIRAAI / "core").is_dir():
    sys.path.insert(0, str(KIRAAI))
sys.path.insert(0, str(ROOT))

from qq_core.request_center import (  # noqa: E402
    KIND_FRIEND,
    KIND_GROUP_INVITE,
    KIND_GROUP_JOIN,
    QQRequest,
    RequestCenter,
)
from tools.qq_request import QQRequestTool  # noqa: E402


def check(name, cond, detail=""):
    assert cond, f"{name}: {detail}"
    print(f"  OK   {name}")


class FakeBot:
    def __init__(self):
        self.calls = []

    async def send_action(self, action, params=None, timeout=10.0):
        self.calls.append((action, dict(params or {})))
        return {"status": "ok", "data": {}}


class FakeAdapter:
    name = "napcat"

    def __init__(self):
        self.bot = FakeBot()


class FakeCtx:
    def __init__(self):
        self.sent = []

    async def send_message_chain(self, sid, chain):
        self.sent.append((sid, "".join(getattr(e, "text", "") for e in chain)))
        return None


class FakeHost:
    def __init__(self, *, auto=True, ask=True, protocol="napcat"):
        self.auto_handle = auto
        self.ask_owner_enabled = ask
        self._protocol = protocol
        self.receipts = []

    def kind_enabled(self, kind):
        return True

    def caller_is_owner(self, event):
        return getattr(event, "caller_is_owner", False)

    def remember_receipt(self, req, event):
        self.receipts.append((req, event))

    async def protocol_name(self, name):
        return self._protocol

    def pick_owner_sids(self, targets, adapter_name):
        if targets == "none":
            return []
        if targets == "all":
            return [f"{adapter_name}:dm:111", f"{adapter_name}:dm:222"]
        if targets == "auto":
            return [f"{adapter_name}:dm:222"]
        return [f"{adapter_name}:dm:{q}" for q in str(targets).split(",") if q]


class FakeEvent:
    sid = "napcat:gm:500"
    caller_is_owner = False
    messages = []


def build_tool(*, auto=True, ask=True, protocol="napcat"):
    center = RequestCenter("/tmp/qqe2_tool_test")
    center._pending.clear()
    center._seen.clear()
    adapter = FakeAdapter()
    ctx = FakeCtx()
    host = FakeHost(auto=auto, ask=ask, protocol=protocol)
    tool = QQRequestTool(ctx=ctx, adapter=adapter, self_id="999", center=center, host=host)
    return tool, center, adapter, ctx, host


def seed(center):
    center.ingest([
        QQRequest(adapter="napcat", kind=KIND_FRIEND, flag="f1",
                  user_id="2386319623", user_name="拾雨", comment="你好", ts=100),
        QQRequest(adapter="napcat", kind=KIND_GROUP_JOIN, flag="g1",
                  user_id="3322046929", user_name="香菇", group_id="500",
                  group_name="绿岛", comment="求进群", ts=101),
        QQRequest(adapter="napcat", kind=KIND_GROUP_INVITE, flag="i1",
                  user_id="12345", user_name="邀请人", group_id="600",
                  group_name="新群", ts=102),
    ])


def test_list():
    async def run():
        tool, center, *_ = build_tool()
        seed(center)
        text = await tool.execute(FakeEvent(), action="list")
        check("list 含好友", "拾雨(2386319623)" in text, text)
        check("list 含加群群名", "绿岛" in text and "香菇" in text, text)
        check("list 含邀请", "[邀请]" in text, text)
        check("list 不带 flag", "f1" not in text and "slreq" not in text, text)
    asyncio.run(run())


def test_approve_friend_with_remark():
    async def run():
        tool, center, adapter, _, host = build_tool()
        seed(center)
        r = await tool.execute(FakeEvent(), action="approve", kind="friend",
                               user_id="2386319623", remark="拾雨")
        check("好友通过文案", "已通过" in r and "拾雨" in r, r)
        action, params = adapter.bot.calls[-1]
        check("调用 set_friend_add_request", action == "set_friend_add_request", action)
        check("flag 从缓存解析", params.get("flag") == "f1", params)
        check("approve=True", params.get("approve") is True)
        check("NapCat 支持 remark", params.get("remark") == "拾雨", params)
        check("通过后登记回执", len(host.receipts) == 1)
        check("通过后移出缓存", center.find("napcat", KIND_FRIEND, user_id="2386319623") is None)
    asyncio.run(run())


def test_reject_group_join():
    async def run():
        tool, center, adapter, _, host = build_tool(protocol="llonebot")
        seed(center)
        r = await tool.execute(FakeEvent(), action="reject", kind="group_join",
                               user_id="3322046929", group_id="500", reason="满员")
        check("拒绝文案", "已拒绝" in r, r)
        action, params = adapter.bot.calls[-1]
        check("调用 set_group_add_request", action == "set_group_add_request")
        check("sub_type=add", params.get("sub_type") == "add")
        check("approve=False", params.get("approve") is False)
        check("reason 透传", params.get("reason") == "满员")
        check("拒绝不登记回执", len(host.receipts) == 0)
    asyncio.run(run())


def test_approve_invite_sub_type():
    async def run():
        tool, center, adapter, *_ = build_tool(protocol="snowluma")
        seed(center)
        await tool.execute(FakeEvent(), action="approve", kind="group_invite",
                           user_id="12345", group_id="600")
        action, params = adapter.bot.calls[-1]
        check("邀请 sub_type=invite", params.get("sub_type") == "invite", params)
    asyncio.run(run())


def test_snowluma_114_payloads():
    """用户自用 SnowLuma 1.14.20：set_friend_add_request 只认 flag/approve。"""
    async def run():
        tool, center, adapter, *_ = build_tool(protocol="snowluma")
        seed(center)
        await tool.execute(FakeEvent(), action="approve", kind="friend",
                           user_id="2386319623", remark="会被忽略")
        action, params = adapter.bot.calls[-1]
        check("1.14 好友通过不传 remark", set(params) == {"flag", "approve"}, params)
        check("1.14 flag 用规范值", params.get("flag") == "f1")
    asyncio.run(run())


def test_delete_friend_protocols():
    async def run():
        for proto, expect in (
            ("napcat", {"temp_block": True}),
            ("snowluma", {"block": True}),
            ("llonebot", {}),
        ):
            tool, _, adapter, *_ = build_tool(protocol=proto)
            await tool.execute(FakeEvent(), action="delete_friend",
                               user_id="2386319623", block=True)
            action, params = adapter.bot.calls[-1]
            check(f"{proto} 调用 delete_friend", action == "delete_friend")
            check(f"{proto} user_id", params.get("user_id") == "2386319623")
            for key, val in expect.items():
                check(f"{proto} {key}={val}", params.get(key) == val, params)
            if proto == "llonebot":
                check("LLO 不传多余参数", set(params) == {"user_id"}, params)
    asyncio.run(run())


def test_delete_friend_invalid():
    async def run():
        tool, _, adapter, *_ = build_tool()
        async def fake(action, params=None, timeout=10.0):
            return {"status": "ok", "data": {"valid": False, "message": "不是好友"}}
        adapter.bot.send_action = fake
        r = await tool.execute(FakeEvent(), action="delete_friend", user_id="1")
        check("valid=false 当失败", r.startswith("❌") and "不是好友" in r, r)
    asyncio.run(run())


def test_leave_group():
    async def run():
        tool, _, adapter, *_ = build_tool()
        r = await tool.execute(FakeEvent(), action="leave_group", group_id="500")
        check("退群文案", "已退出" in r, r)
        action, params = adapter.bot.calls[-1]
        check("调用 set_group_leave", action == "set_group_leave")
        check("只有 group_id（无解散）", set(params) == {"group_id"}, params)
    asyncio.run(run())


def _has_message_chain() -> bool:
    try:
        from core.chat.message_utils import MessageChain  # noqa: F401
        return True
    except Exception:
        return False


@pytest.mark.skipif(not _has_message_chain(), reason="需要真实框架的 MessageChain")
def test_ask_owner_targets():
    async def run():
        tool, _, _, ctx, _ = build_tool()
        await tool.execute(FakeEvent(), action="ask_owner", question="要同意吗？")
        check("auto 只发一个", len(ctx.sent) == 1 and ctx.sent[0][0] == "napcat:dm:222", ctx.sent)
        check("问句带原文", "要同意吗？" in ctx.sent[0][1])

        ctx.sent.clear()
        await tool.execute(FakeEvent(), action="ask_owner", question="q", targets="all")
        check("all 发全部", len(ctx.sent) == 2, ctx.sent)

        ctx.sent.clear()
        await tool.execute(FakeEvent(), action="ask_owner", question="q", targets="111")
        check("指定发一个", len(ctx.sent) == 1 and ctx.sent[0][0] == "napcat:dm:111")

        r = await tool.execute(FakeEvent(), action="ask_owner", question="q", targets="none")
        check("无目标时明确报错", r.startswith("❌"), r)
    asyncio.run(run())


def test_auto_gate():
    async def run():
        tool, center, adapter, _, _ = build_tool(auto=False)
        seed(center)
        ev = FakeEvent()
        r = await tool.execute(ev, action="approve", kind="friend", user_id="2386319623")
        check("auto 关 + 非主人 → 拦截", r.startswith("❌") and "ask_owner" in r, r)
        check("拦截时不调用协议端", len(adapter.bot.calls) == 0)

        ev.caller_is_owner = True
        r = await tool.execute(ev, action="approve", kind="friend", user_id="2386319623")
        check("auto 关 + 主人 → 放行", r.startswith("✅"), r)
    asyncio.run(run())


def main():
    test_list()
    test_approve_friend_with_remark()
    test_reject_group_join()
    test_approve_invite_sub_type()
    test_join_shows_applicant_and_inviter()
    test_join_two_applicants_approve_each()
    test_join_flag_fallback()
    test_snowluma_114_payloads()
    test_delete_friend_protocols()
    test_delete_friend_invalid()
    test_leave_group()
    test_ask_owner_targets()
    test_auto_gate()
    print("\n=== request_tool 全部通过 ===")


def test_join_shows_applicant_and_inviter():
    async def run():
        tool, center, *_ = build_tool()
        center.ingest([QQRequest(
            adapter="napcat", kind=KIND_GROUP_JOIN, flag="j1",
            user_id="111", user_name="拉比",
            inviter_id="999", inviter_name="hliko",
            group_id="600", group_name="绿岛酒吧", ts=110,
        )])
        text = await tool.execute(FakeEvent(), action="list", kind="group_join")
        check("列表申请人 QQ", "拉比(111)" in text, text)
        check("列表邀请人 QQ", "邀请人 hliko(999)" in text, text)
        check("列表群名", "绿岛酒吧" in text, text)
    asyncio.run(run())

def test_join_two_applicants_approve_each():
    async def run():
        tool, center, adapter, *_ = build_tool(protocol="snowluma")
        center.ingest([
            QQRequest(adapter="napcat", kind=KIND_GROUP_JOIN, flag="j1",
                      user_id="111", user_name="拉比", inviter_id="999",
                      group_id="600", ts=1),
            QQRequest(adapter="napcat", kind=KIND_GROUP_JOIN, flag="j2",
                      user_id="222", user_name="拉菲", inviter_id="999",
                      group_id="600", ts=2),
        ])
        await tool.execute(FakeEvent(), action="approve", kind="group_join",
                           user_id="111", group_id="600")
        check("第一个申请人 flag", adapter.bot.calls[-1][1].get("flag") == "j1",
              adapter.bot.calls[-1][1])
        await tool.execute(FakeEvent(), action="approve", kind="group_join",
                           user_id="222", group_id="600")
        check("第二个申请人 flag", adapter.bot.calls[-1][1].get("flag") == "j2",
              adapter.bot.calls[-1][1])
        check("sub_type=add", adapter.bot.calls[-1][1].get("sub_type") == "add")
    asyncio.run(run())

def test_join_flag_fallback():
    async def run():
        tool, center, adapter, *_ = build_tool(protocol="snowluma")
        center.ingest([QQRequest(
            adapter="napcat", kind=KIND_GROUP_JOIN, flag="j9",
            user_id="", group_id="600", ts=3,
        )])
        r = await tool.execute(FakeEvent(), action="approve", kind="group_join",
                               group_id="600", flag="j9")
        check("flag 兜底成功", r.startswith("✅"), r)
        check("flag 兜底用对 flag",
              adapter.bot.calls[-1][1].get("flag") == "j9", adapter.bot.calls[-1][1])
    asyncio.run(run())

if __name__ == "__main__":
    main()


def test_group_join_retry_after_stale_flag():
    """审批失败（旧 flag 被重新提交顶掉）→ 刷新缓存 → 换新 flag 重试一次。"""
    async def run():
        tool, center, adapter, ctx, host = build_tool()
        req = QQRequest(adapter="napcat", kind=KIND_GROUP_JOIN, flag="old-flag",
                        user_id="2336377720", user_name="没礼帽", group_id="700",
                        group_name="绿岛", ts=100)
        center.ingest([req])
        calls = []

        async def send_action(action, params=None, timeout=10.0):
            calls.append((action, dict(params or {})))
            if len(calls) == 1:
                return {"status": "failed", "retcode": 1200,
                        "wording": "group request not found"}
            return {"status": "ok", "data": {}}

        adapter.bot.send_action = send_action
        scanned = []

        async def _scan(silent=False):
            scanned.append(silent)
            center.ingest([QQRequest(adapter="napcat", kind=KIND_GROUP_JOIN,
                                     flag="new-flag", user_id="2336377720",
                                     user_name="没礼帽", group_id="700",
                                     group_name="绿岛", ts=200)])

        host._scan_group_requests = _scan
        text = await tool.execute(FakeEvent(), action="approve", kind="group_join",
                                  user_id="2336377720", group_id="700")
        check("失败后刷新缓存", scanned == [True], str(scanned))
        check("调用两次且第二次用新 flag",
              len(calls) == 2 and calls[1][1]["flag"] == "new-flag", str(calls))
        check("重试成功返回已通过", text.startswith("✅"), text)
        check("新旧条目都已从待处理移除",
              center.find("napcat", KIND_GROUP_JOIN, user_id="2336377720") is None,
              str(center.pending("napcat")))
    asyncio.run(run())


def test_delete_friend_block_string_false():
    """block 传字符串 "false" 不能被 bool() 当成 True（否则会误拉黑）。"""
    async def run():
        tool, _, adapter, *_ = build_tool(protocol="napcat")
        await tool.execute(FakeEvent(), action="delete_friend",
                           user_id="2386319623", block="false")
        action, params = adapter.bot.calls[-1]
        check("字符串 false → temp_block=False", params.get("temp_block") is False, params)
        check("返回文案不写已拉黑", "已拉黑" not in await tool.execute(
            FakeEvent(), action="delete_friend", user_id="2386319623", block="false"))
    asyncio.run(run())
