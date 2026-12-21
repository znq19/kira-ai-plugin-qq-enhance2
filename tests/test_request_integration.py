"""插件级集成：事件 → 通知 → 工具审批 → 回执 → 去重。"""

import asyncio
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).parent.parent
KIRAAI = Path("/var/minis/workspace/qq_enhance2_design/kiraai_latest")
if (KIRAAI / "core").is_dir():
    sys.path.insert(0, str(KIRAAI))
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

from tests.real_adapter import _has_real_framework, make_real_adapter  # noqa: E402

pytestmark = pytest.mark.skipif(
    not _has_real_framework(), reason="需要真实 KiraAI 框架")

SELF_ID = "3003003"
GID = 188395693
SID = f"napcat:gm:{GID}"
FRIEND_QQ = "2386319623"


def check(name, cond, detail=""):
    assert cond, f"{name}: {detail}"
    print(f"  OK   {name}")


async def build_plugin(adapter, overrides=None):
    from core.plugin.manager import PluginManager
    from core.plugin.plugin_context import PluginContext
    from core.plugin import registry

    for name in ("_plugin_classes", "_plugin_components", "_plugin_load_errors",
                 "_plugin_manifests", "_plugin_module_dirs", "_plugin_module_paths",
                 "_plugin_schemas", "_plugin_infos", "_module_to_plugin"):
        if hasattr(registry, name):
            getattr(registry, name).clear()

    context = object.__new__(PluginContext)
    context.config = {}
    context.tool_mgr = None
    context.adapter_mgr = type("AM", (), {
        "get_adapter": staticmethod(lambda n: adapter),
        "get_adapters": staticmethod(lambda: {adapter.info.name: adapter}),
    })()
    published = []

    class EB:
        @staticmethod
        async def publish(e):
            published.append(e)
    context.event_bus = EB()
    context.provider_mgr = None
    context.plugin_mgr = PluginManager(context)

    pid = await context.plugin_mgr.load_plugin_from_dir(ROOT, auto_install=False)
    inst = context.plugin_mgr.get_plugin_inst(pid)
    for key, value in (overrides or {}).items():
        setattr(inst, key, value)
    await inst.initialize()
    # 每个用例用独立缓存目录，避免上一次运行的 requests.json 影响去重
    from qq_core.request_center import RequestCenter
    try:
        await inst.request_center.stop()
    except Exception:
        pass
    inst.request_center = RequestCenter(tempfile.mkdtemp(prefix="qqe2_req_int_"))
    await inst.request_center.start()
    return inst, published


async def stop(inst):
    try:
        await inst.terminate()
    except Exception:
        pass


def friend_event(flag="f1", qq=FRIEND_QQ):
    return {
        "post_type": "request", "request_type": "friend",
        "user_id": int(qq), "comment": "我是数字生命",
        "flag": flag, "time": int(time.time()), "self_id": int(SELF_ID),
    }


def test_friend_request_notify_and_approve():
    async def run():
        adapter, queue, calls = make_real_adapter(
            self_id=SELF_ID, adapter_name="napcat",
            nicknames={FRIEND_QQ: "拾雨"},
        )
        inst, published = await build_plugin(adapter, {"request_friend": True})
        inst._bot_active[SID] = time.time()

        await inst._process_request_event(friend_event(), adapter.bot)
        check("入库 1 条", len(inst.request_center.pending("napcat")) == 1)
        check("发布 1 条通知", len(published) == 1, str(len(published)))
        text = "".join(e.repr for e in published[0].message.chain)
        check("通知带 QQ", FRIEND_QQ in text, text)
        check("通知带昵称", "拾雨" in text, text)
        check("通知带验证消息", "数字生命" in text, text)
        check("通知带待处理计数", "待处理：好友 1" in text, text)
        check("通知是 notice", published[0].message.is_notice is True)

        # 重复事件 → 不重复通知
        await inst._process_request_event(friend_event(), adapter.bot)
        check("重复事件不重复通知", len(published) == 1, str(len(published)))

        # 用工具审批
        from tools.qq_request import QQRequestTool

        class Ev:
            sid = SID
            messages = []
        tool = QQRequestTool(
            ctx=inst.ctx, adapter=adapter, self_id=SELF_ID,
            center=inst.request_center, host=inst,
        )
        reply = await tool.execute(Ev(), action="approve", kind="friend",
                                   user_id=FRIEND_QQ)
        check("工具审批成功", reply.startswith("✅"), reply)
        action, params = calls[-1]
        check("调用 set_friend_add_request", action == "set_friend_add_request", action)
        check("approve=True", params.get("approve") is True)
        check("flag 正确", params.get("flag") == "f1", params)
        check("回执已登记", len(inst._request_receipts) == 1)

        # friend_add → 回执发回原会话
        await inst._handle_request_outcome(
            {"notice_type": "friend_add", "user_id": int(FRIEND_QQ)}, "napcat")
        check("回执已发布", len(published) == 2, str(len(published)))
        receipt = "".join(e.repr for e in published[1].message.chain)
        check("回执文案", "回执" in receipt and "已成为好友" in receipt, receipt)
        check("回执会话=原会话", published[1].session.sid == SID, published[1].session.sid)
        check("回执后台账清空", not inst._request_receipts)

        await stop(inst)
    asyncio.run(run())


def test_patch_path_end_to_end():
    """模拟协议端 WS：事件经过 handle_message 补丁 → 插件通知。"""

    async def run():
        adapter, queue, calls = make_real_adapter(
            self_id=SELF_ID, adapter_name="napcat",
            nicknames={FRIEND_QQ: "拾雨"},
        )
        inst, published = await build_plugin(adapter, {"request_friend": True})
        inst._bot_active[SID] = time.time()

        class FakeClient:
            self_id = SELF_ID

            def __init__(self):
                self.passthrough = []

            async def handle_message(self, data):
                self.passthrough.append(data)

        client = FakeClient()
        status = inst._ensure_request_hook("napcat", client)
        check("补丁安装", status == "patched", status)

        await client.handle_message(friend_event(flag="f2"))
        for _ in range(20):
            await asyncio.sleep(0.01)
            if published:
                break
        check("补丁路径触发通知", len(published) == 1, str(len(published)))
        text = "".join(e.repr for e in published[0].message.chain)
        check("补丁路径通知内容", "好友申请" in text and FRIEND_QQ in text, text)
        check("原方法仍收到事件", len(client.passthrough) == 1)

        # 同一 flag 再走 IM 路径（未来框架）→ 去重，不重复通知
        await inst._process_request_event(friend_event(flag="f2"), adapter.bot)
        check("双路径去重", len(published) == 1, str(len(published)))

        await stop(inst)

    asyncio.run(run())


def test_poll_path_end_to_end():
    """轮询路径：get_group_system_msg → 只通知新条目，首轮静默。"""

    async def run():
        payload = {"status": "ok", "data": {
            "join_requests": [{
                "request_id": 900, "invitor_uin": 2386319623,
                "invitor_nick": "拾雨", "group_id": GID, "group_name": "绿岛",
                "message": "求进群", "checked": False, "actor": 0,
                "requester_nick": "拾雨",
            }],
            "invited_requests": [],
        }}
        adapter, queue, calls = make_real_adapter(
            self_id=SELF_ID, adapter_name="napcat",
            api_overrides={"get_group_system_msg": lambda p: payload},
        )
        inst, published = await build_plugin(adapter, {"request_group_join": True})
        inst._bot_active[SID] = time.time()

        await inst._scan_group_requests(silent=True)
        check("首轮静默：入库但不通知",
              len(inst.request_center.pending("napcat")) == 1 and published == [])

        await inst._scan_group_requests(silent=False)
        check("同一条不重复通知", published == [])

        # 新一条 → 通知
        payload["data"]["join_requests"].append({
            "request_id": 901, "invitor_uin": 3322046929,
            "invitor_nick": "香菇", "group_id": GID, "group_name": "绿岛",
            "message": "我也来", "checked": False, "actor": 0,
            "requester_nick": "香菇",
        })
        await inst._scan_group_requests(silent=False)
        check("新条目触发通知", len(published) == 1, str(len(published)))
        text = "".join(e.repr for e in published[0].message.chain)
        check("加群通知发到本群", published[0].session.sid == SID, published[0].session.sid)
        check("加群通知内容", "加群申请" in text and "香菇" in text, text)
        await stop(inst)

    asyncio.run(run())


def test_hot_reload_no_residue():
    """热重载：terminate 后处理器/补丁清理干净，新实例重新安装。"""
    from core.adapter.src.qq.napcat_client.client import NapCatWebSocketClient

    async def run():
        adapter, queue, calls = make_real_adapter(
            self_id=SELF_ID, adapter_name="napcat", nicknames={FRIEND_QQ: "拾雨"})
        inst, published = await build_plugin(adapter, {"request_friend": True})
        rev = inst._on_raw_request.__func__.__globals__["request_events"]
        client = adapter.bot
        native = hasattr(client, "request_event")
        registered_callbacks = (
            len(getattr(client, "event_callbacks", {}).get("request", []))
            if native else 0
        )
        check("重载前：handler=1", rev.handler_count() == 1, rev.handler_count())
        if native:
            check("重载前：走原生通道", inst._request_hooks.get("napcat") == "native")
            check("重载前：原生回调已注册", registered_callbacks >= 1)
            check("重载前：未打补丁",
                  not getattr(NapCatWebSocketClient.handle_message, "_qqe2_request_hook", False))
        else:
            check("重载前：类已打补丁",
                  getattr(NapCatWebSocketClient.handle_message, "_qqe2_request_hook", False))

        # 重复 initialize 不应重复注册/起第二个轮询
        await inst.initialize()
        check("重复 initialize 不重复注册", rev.handler_count() == 1, rev.handler_count())

        await stop(inst)
        check("terminate 后 handler 清空", rev.handler_count() == 0, rev.handler_count())
        if native:
            check("terminate 后原生回调 -1",
                  len(client.event_callbacks["request"]) == registered_callbacks - 1,
                  len(client.event_callbacks["request"]))
        else:
            check("terminate 后补丁还原",
                  not getattr(NapCatWebSocketClient.handle_message, "_qqe2_request_hook", False))

        inst2, _ = await build_plugin(adapter, {"request_friend": True})
        rev2 = inst2._on_raw_request.__func__.__globals__["request_events"]
        check("新实例重新注册", rev2.handler_count() == 1)
        if native:
            check("新实例重新挂原生回调",
                  len(adapter.bot.event_callbacks["request"]) == registered_callbacks,
                  len(adapter.bot.event_callbacks["request"]))
        else:
            check("新实例重新打补丁",
                  getattr(NapCatWebSocketClient.handle_message, "_qqe2_request_hook", False))
        await stop(inst2)
    asyncio.run(run())


def test_new_adapter_instance_rebind():
    """WebUI 重启适配器（新实例）后，钩子能装到新 client 上。"""

    async def run():
        adapter, queue, calls = make_real_adapter(
            self_id=SELF_ID, adapter_name="napcat", nicknames={FRIEND_QQ: "拾雨"})
        inst, _ = await build_plugin(adapter, {"request_friend": True})
        adapter2, *_ = make_real_adapter(
            self_id=SELF_ID, adapter_name="napcat", nicknames={FRIEND_QQ: "拾雨"})

        class Mgr:
            @staticmethod
            def get_adapter(name):
                return adapter2 if name == "napcat" else None

            @staticmethod
            def get_adapters():
                return {"napcat": adapter2}

        inst.ctx.adapter_mgr = Mgr()
        inst._refresh_adapters()
        check("新适配器实例进入映射", inst._adapters["napcat"][0] is adapter2)

        status = inst._ensure_request_hook("napcat", adapter2.bot)
        check("新 client 走补丁/原生", status in ("patched", "native"), status)
        await stop(inst)
    asyncio.run(run())


def test_im_delivery_path():
    """未来框架把 request 作为 IM 事件投递时的入口（与补丁路径去重）。"""
    from core.chat.message_utils import KiraIMMessage, KiraMessageEvent
    from core.chat import MessageChain
    from core.chat.session import Group, User

    async def run():
        adapter, queue, calls = make_real_adapter(
            self_id=SELF_ID, adapter_name="napcat", nicknames={FRIEND_QQ: "拾雨"})
        inst, published = await build_plugin(adapter, {"request_friend": True})
        inst._bot_active[SID] = time.time()

        raw = friend_event(flag="im-1")
        raw["comment"] = "从 IM 通道来"
        ev = KiraMessageEvent(
            adapter=adapter.info,
            supported_elements=["text"],
            message=KiraIMMessage(
                timestamp=int(time.time()),
                message_id="None",
                group=Group(group_id=str(GID)),
                sender=User(user_id=FRIEND_QQ, nickname="拾雨"),
                is_notice=True,
                is_mentioned=False,
                self_id=SELF_ID,
                bot=User(user_id=SELF_ID, nickname="bot"),
                chain=MessageChain(),
                raw_message=raw,
            ),
            timestamp=int(time.time()),
        )
        await inst.on_im_message(ev)
        for _ in range(20):
            await asyncio.sleep(0.01)
            if published:
                break
        check("IM 通道触发通知", len(published) == 1, len(published))
        text = "".join(e.repr for e in published[0].message.chain)
        check("IM 通道内容", "从 IM 通道来" in text, text)

        # 同一 flag 再走补丁路径 → 去重
        await inst._process_request_event(raw, adapter.bot)
        check("IM + 补丁去重", len(published) == 1, len(published))
        await stop(inst)
    asyncio.run(run())


def test_tools_request_switch():
    """tools_request 是独立总开关：默认关；关了只通知不处理。"""
    async def run():
        adapter, queue, calls = make_real_adapter(
            self_id=SELF_ID, adapter_name="napcat", nicknames={FRIEND_QQ: "拾雨"})

        inst, _ = await build_plugin(adapter, {"request_friend": True})
        check("默认关：不注入 qq_request", inst._request_tool_active() is False)
        check("默认值 False", inst.tools_request is False)
        await stop(inst)

        inst2, _ = await build_plugin(
            adapter, {"request_friend": True, "tools_request": True})
        check("开启后注入", inst2._request_tool_active() is True)
        await stop(inst2)

        inst3, _ = await build_plugin(adapter, {"tools_request": True})
        check("只有总开关、没具体能力 → 不注入",
              inst3._request_tool_active() is False)
        await stop(inst3)
    asyncio.run(run())


def test_default_off_no_capture():
    async def run():
        adapter, queue, calls = make_real_adapter(self_id=SELF_ID, adapter_name="napcat")
        inst, published = await build_plugin(adapter, {"request_friend": False})
        await inst._process_request_event(friend_event(), adapter.bot)
        check("默认关：不采集", inst.request_center.pending("napcat") == [])
        check("默认关：不通知", published == [])
        await stop(inst)
    asyncio.run(run())


def test_auto_off_gate():
    async def run():
        adapter, queue, calls = make_real_adapter(self_id=SELF_ID, adapter_name="napcat")
        inst, published = await build_plugin(adapter, {
            "request_friend": True,
            "request_auto_handle": False,
            "request_owner_sessions": [FRIEND_QQ],
        })
        inst._bot_active[SID] = time.time()
        await inst._process_request_event(friend_event(), adapter.bot)

        from tools.qq_request import QQRequestTool

        class Ev:
            sid = SID
            messages = []
        tool = QQRequestTool(
            ctx=inst.ctx, adapter=adapter, self_id=SELF_ID,
            center=inst.request_center, host=inst,
        )
        reply = await tool.execute(Ev(), action="approve", kind="friend",
                                   user_id=FRIEND_QQ)
        check("auto 关 + 群会话非主人 → 拦截", reply.startswith("❌"), reply)
        check("拦截时不发协议请求", not any(c[0] == "set_friend_add_request" for c in calls))
        await stop(inst)
    asyncio.run(run())



def test_snowluma_22_notice_and_pending():
    """SnowLuma eventType=22：通知里申请人/邀请人分开，且都能看到 QQ + 昵称。"""
    async def run():
        adapter, queue, calls = make_real_adapter(
            self_id=SELF_ID, adapter_name="snowluma",
            nicknames={"3506046659": "hliko", "123456": "拉比"},
        )
        inst, published = await build_plugin(adapter, {"request_group_join": True})
        inst._bot_active[SID] = time.time()
        event = {
            "post_type": "request", "request_type": "group",
            "sub_type": "invite", "group_id": GID,
            "user_id": 3506046659, "invited_id": 123456,
            "comment": "", "time": int(time.time()),
            "self_id": int(SELF_ID),
            "flag": f"slreq:1:1796212368671878:{GID}:22:0",
        }
        await inst._process_request_event(event, adapter.bot)
        check("22 入库 1 条", len(inst.request_center.pending("snowluma")) == 1)
        req = inst.request_center.pending("snowluma")[0]
        check("22 kind=group_join", req.kind == "group_join", req.kind)
        check("22 申请人", req.user_id == "123456", req.user_id)
        check("22 邀请人", req.inviter_id == "3506046659", req.inviter_id)
        check("22 发布 1 条通知", len(published) == 1, str(len(published)))
        text = "".join(e.repr for e in published[0].message.chain)
        check("通知含申请人 QQ", "123456" in text, text)
        check("通知含申请人昵称", "拉比" in text, text)
        check("通知含邀请人 QQ", "3506046659" in text, text)
        check("通知含邀请人昵称", "hliko" in text, text)
        check("不再写成邀请 bot", "邀请你加入群" not in text, text)
        await stop(inst)
    asyncio.run(run())

def test_legacy_snowluma_poll_fills_applicant_from_ignored_notifies():
    """旧版 SnowLuma（1.14.20）：列表行缺申请人 QQ → get_group_ignored_notifies 补全。"""
    async def run():
        legacy_row = {
            "group_id": GID, "group_name": "绿岛酒吧", "request_id": 1797832968533576,
            "requester_uin": 0, "requester_nick": "", "invitor_uin": 0, "invitor_nick": "",
            "message": "", "checked": False,
            "flag": f"slreq:1:1797832968533576:{GID}:2:0",
        }
        ignored_row = dict(legacy_row, requester_uin=2336377720,
                           requester_nick="没礼帽", message="让我进群")
        adapter, queue, calls = make_real_adapter(
            self_id=SELF_ID, adapter_name="snowluma",
            api_overrides={
                "get_group_system_msg": lambda p: {"status": "ok", "data": [legacy_row]},
                "get_group_ignored_notifies": lambda p: {"status": "ok", "data": [ignored_row]},
            },
        )
        inst, published = await build_plugin(adapter, {"request_group_join": True})
        await inst._scan_group_requests(silent=True)
        pend = inst.request_center.pending("snowluma")
        check("轮询入库 1 条", len(pend) == 1, str(pend))
        check("申请人 QQ 补全", pend[0].user_id == "2336377720", pend[0].user_id)
        check("昵称补全", pend[0].user_name == "没礼帽", pend[0].user_name)
        check("调用了 get_group_ignored_notifies",
              any(a == "get_group_ignored_notifies" for a, _ in calls), str(calls))
        await stop(inst)
    asyncio.run(run())

def main():
    test_friend_request_notify_and_approve()
    test_snowluma_22_notice_and_pending()
    test_patch_path_end_to_end()
    test_poll_path_end_to_end()
    test_legacy_snowluma_poll_fills_applicant_from_ignored_notifies()
    test_hot_reload_no_residue()
    test_new_adapter_instance_rebind()
    test_im_delivery_path()
    test_tools_request_switch()
    test_default_off_no_capture()
    test_auto_off_gate()
    print("\n=== request_integration 全部通过 ===")


if __name__ == "__main__":
    main()
