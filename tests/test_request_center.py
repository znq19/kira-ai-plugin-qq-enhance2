"""请求中心单测：三家字段归一化 / 去重 / 持久化 / 轮询合并。

覆盖的坑（均已对源码验证）：
- NapCat `join_requests` 没有 `requester_uin`，申请人在 `invitor_uin`；
- NapCat/LLOneBot `invited_requests.invitor_uin` 是 bot 自己（user1），
  真正邀请人在 `actor`（user2）；
- SnowLuma 统一数组，add/invite 靠 flag eventType 或
  requester==invitor 判定；
- 只认 checked，不用 actor 判断"已处理"。
"""

import asyncio
import json
import sys
import tempfile
import time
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
    normalize_event,
    normalize_system_msg,
    parse_snowluma_flag,
)

SELF = "999"


def check(name, cond, detail=""):
    assert cond, f"{name}: {detail}"
    print(f"  OK   {name}")


def test_event_friend_and_group():
    friend = normalize_event({
        "post_type": "request", "request_type": "friend",
        "user_id": 990000004, "comment": "你好", "flag": "ft-1",
    }, "napcat", SELF)[0]
    check("好友事件 kind", friend.kind == KIND_FRIEND)
    check("好友事件 QQ", friend.user_id == "990000004")
    check("好友事件 flag", friend.flag == "ft-1")

    add = normalize_event({
        "post_type": "request", "request_type": "group", "sub_type": "add",
        "group_id": 500, "user_id": 990000004, "comment": "求进群", "flag": "g-1",
    }, "napcat", SELF)[0]
    check("加群事件 kind", add.kind == KIND_GROUP_JOIN)
    check("加群事件群号", add.group_id == "500")

    invite = normalize_event({
        "post_type": "request", "request_type": "group", "sub_type": "invite",
        "group_id": 600, "user_id": 12345, "comment": "", "flag": "g-2",
    }, "snowluma", SELF)[0]
    check("邀请事件 kind", invite.kind == KIND_GROUP_INVITE)
    check("邀请事件邀请人", invite.user_id == "12345")

    # 邀请事件给成自己 → 视为未知，不把 bot 当邀请人
    bad = normalize_event({
        "post_type": "request", "request_type": "group", "sub_type": "invite",
        "group_id": 600, "user_id": 999, "flag": "g-3",
    }, "napcat", SELF)[0]
    check("邀请人=自己时置空", bad.user_id == "")


def test_napcat_system_msg():
    payload = {"status": "ok", "data": {
        "invited_requests": [{
            "request_id": 111, "invitor_uin": 999, "invitor_nick": "bot",
            "group_id": 600, "group_name": "H", "message": "",
            "checked": False, "actor": 12345,
        }],
        "join_requests": [{
            "request_id": 222, "invitor_uin": 990000004,
            "invitor_nick": "拾雨", "group_id": 500, "group_name": "G",
            "message": "hi", "checked": False, "actor": 0,
            "requester_nick": "拾雨",
        }],
    }}
    reqs = normalize_system_msg(payload, "napcat", SELF)
    by_kind = {r.kind: r for r in reqs}
    inv = by_kind[KIND_GROUP_INVITE]
    check("NapCat 邀请用 actor 兜底", inv.user_id == "12345", inv.user_id)
    check("NapCat 邀请 flag=request_id", inv.flag == "111")
    join = by_kind[KIND_GROUP_JOIN]
    check("NapCat 申请人取 invitor_uin", join.user_id == "990000004", join.user_id)
    check("NapCat 申请人昵称", join.user_name == "拾雨", join.user_name)


def test_llonebot_system_msg():
    payload = {"status": "ok", "data": {
        "join_requests": [{
            "request_id": 1, "requester_uin": 990000004,
            "requester_nick": "拾雨", "message": "hi", "group_id": 500,
            "group_name": "G", "checked": False, "actor": 999,
        }],
        "invited_requests": [{
            "request_id": 2, "invitor_uin": 999, "invitor_nick": "bot",
            "group_id": 600, "group_name": "H", "checked": False, "actor": 12345,
        }],
    }}
    reqs = normalize_system_msg(payload, "llonebot", SELF)
    by_kind = {r.kind: r for r in reqs}
    check("LLO 申请人", by_kind[KIND_GROUP_JOIN].user_id == "990000004")
    check("LLO 邀请人", by_kind[KIND_GROUP_INVITE].user_id == "12345")


def test_snowluma_system_msg():
    """SnowLuma 统一数组：新旧两代 eventType 语义相反（2026-12-21 线上实证）。

    ≤2.4.0：加群申请=2、邀请 bot 自己=10、成员邀请他人=22（wire 值被二次映射）
    ≥2.4.1：加群申请=1、邀请 bot 自己=2（target_uin=bot）、成员邀请他人=22
    """
    payload = {"status": "ok", "data": [
        {   # 新版 SnowLuma（>=2.4.1）普通加群：eventType=1
            "group_id": 500, "group_name": "G", "request_id": 3,
            "requester_uin": 990000004, "requester_nick": "拾雨",
            "target_uin": 990000004, "target_nick": "拾雨",
            "invitor_uin": 0, "invitor_nick": "", "message": "hi",
            "checked": False, "flag": "slreq:1:3:500:1:0",
        },
        {   # 旧版 SnowLuma（<=2.4.0）的"邀请 bot 自己"：eventType=10
            "group_id": 600, "group_name": "H", "request_id": 4,
            "requester_uin": 12345, "requester_nick": "邀请人",
            "invitor_uin": 12345, "invitor_nick": "邀请人", "message": "",
            "checked": False, "flag": "slreq:1:4:600:10:0",
        },
        {   # 新版 SnowLuma 的"邀请 bot 自己"：eventType=2 + target_uin=bot
            "group_id": 600, "group_name": "H", "request_id": 5,
            "requester_uin": 12345, "requester_nick": "邀请人",
            "target_uin": 999, "target_nick": "bot",
            "invitor_uin": 12345, "invitor_nick": "邀请人", "message": "",
            "checked": False, "flag": "slreq:1:5:600:2:0",
        },
        {   # 旧版 SnowLuma 的真加群申请：eventType=2（无 target 字段）—— 线上踩坑
            "group_id": 700, "group_name": "I", "request_id": 6,
            "requester_uin": 990000003, "requester_nick": "没礼帽",
            "invitor_uin": 0, "invitor_nick": "", "message": "",
            "checked": False, "flag": "slreq:1:6:700:2:0",
        },
    ]}
    reqs = normalize_system_msg(payload, "snowluma", SELF)
    by_flag = {r.flag: r for r in reqs}
    check("SL 新版 add → join", by_flag["slreq:1:3:500:1:0"].kind == KIND_GROUP_JOIN
          and by_flag["slreq:1:3:500:1:0"].user_id == "990000004")
    check("SL 旧版自邀(10) → invite",
          by_flag["slreq:1:4:600:10:0"].kind == KIND_GROUP_INVITE,
          by_flag["slreq:1:4:600:10:0"].kind)
    check("SL 新版自邀(2+target=bot) → invite",
          by_flag["slreq:1:5:600:2:0"].kind == KIND_GROUP_INVITE,
          by_flag["slreq:1:5:600:2:0"].kind)
    check("SL 旧版加群(2，无 target) → join（本次修复核心）",
          by_flag["slreq:1:6:700:2:0"].kind == KIND_GROUP_JOIN
          and by_flag["slreq:1:6:700:2:0"].user_id == "990000003",
          by_flag["slreq:1:6:700:2:0"].kind)
    check("SL flag 解析", parse_snowluma_flag("slreq:1:4:600:2:0") == 2)

def test_snowluma_242_system_msg():
    """SnowLuma 2.4.2：多出 target/invitor/operator *_status 字段；邀请人未知时不丢弃。"""
    payload = {"status": "ok", "data": [
        {
            "group_id": 500, "group_name": "G", "request_id": 31,
            "requester_uin": 990000004, "requester_nick": "拾雨",
            "target_uin": 990000004, "target_nick": "拾雨",
            "target_status": "known",
            "invitor_uin": 0, "invitor_nick": "", "invitor_status": "unknown",
            "operator_uin": 0, "operator_nick": "", "operator_status": "unknown",
            "message": "hi", "checked": False, "flag": "slreq:1:31:500:1:0",
        },
        {
            "group_id": 600, "group_name": "H", "request_id": 32,
            "requester_uin": 0, "requester_nick": "",
            "target_uin": 999, "target_nick": "bot", "target_status": "known",
            "invitor_uin": 0, "invitor_nick": "", "invitor_status": "unknown",
            "operator_uin": 12345, "operator_nick": "管理", "operator_status": "known",
            "message": "来玩", "checked": False, "flag": "slreq:1:32:600:2:0",
        },
    ]}
    reqs = normalize_system_msg(payload, "snowluma", SELF)
    by_kind = {r.kind: r for r in reqs}
    check("2.4.2 add 正常", by_kind[KIND_GROUP_JOIN].user_id == "990000004")
    inv = by_kind[KIND_GROUP_INVITE]
    check("2.4.2 邀请人未知也保留", inv is not None and inv.group_id == "600", reqs)
    check("2.4.2 邀请人未知 → 空 QQ", inv.user_id == "", inv.user_id)
    check("2.4.2 验证消息保留", inv.comment == "来玩")


def test_checked_filter_and_dedupe():
    payload = [
        {
            "group_id": 500, "group_name": "G", "request_id": 3,
            "requester_uin": 990000004, "requester_nick": "拾雨",
            "invitor_uin": 0, "invitor_nick": "", "message": "hi",
            "checked": True, "flag": "slreq:1:3:500:1:0",
        },
        {
            "group_id": 600, "group_name": "H", "request_id": 4,
            "requester_uin": 12345, "requester_nick": "邀请人",
            "invitor_uin": 12345, "invitor_nick": "邀请人", "message": "",
            "checked": False, "flag": "slreq:1:4:600:2:0",
        },
    ]
    reqs = normalize_system_msg(payload, "snowluma", SELF)

    async def run():
        center = RequestCenter(tempfile.mkdtemp(prefix="qqe2_req_"))
        await center.start()
        fresh = center.sync_poll("snowluma", reqs)
        check("checked 不入待处理", all(r.checked is False for r in fresh) and len(fresh) == 1)
        again = center.sync_poll("snowluma", reqs)
        check("同一 flag 不重复通知", again == [], str(again))

        # 已处理 → 从待处理移除
        handled = [QQRequest.from_dict({**reqs[1].to_dict(), "checked": True})]
        center.sync_poll("snowluma", handled)
        check("checked 移出待处理", center.summary("snowluma")[KIND_GROUP_INVITE] == 0)

        # 持久化往返
        await center.save()
        center2 = RequestCenter(center._path.parent)
        await center2.start()
        check("持久化往返", center2.summary("snowluma")[KIND_GROUP_INVITE] == 0)

    asyncio.run(run())


def test_dedupe_ttl():
    async def run():
        center = RequestCenter(tempfile.mkdtemp(prefix="qqe2_req_"), dedupe_seconds=30)
        await center.start()
        req = QQRequest(adapter="napcat", kind=KIND_FRIEND, flag="f1",
                        user_id="1", ts=1)
        check("首次入库", len(center.ingest([req])) == 1)
        check("重复入库不通知", center.ingest([req]) == [])
        center.remove(req)
        check("移除后同 flag 仍不重复（seen 生效）",
              center.ingest([req]) == [])

    asyncio.run(run())


def main():
    test_event_friend_and_group()
    test_napcat_system_msg()
    test_llonebot_system_msg()
    test_snowluma_system_msg()
    test_snowluma_242_system_msg()
    test_checked_filter_and_dedupe()
    test_dedupe_ttl()
    test_snowluma_event_22_third_party_invite()
    test_snowluma_event_2_self_invite()
    test_legacy_self_invite()
    test_snowluma_poll_22()
    test_two_applicants_same_inviter_find()
    test_migrate_old_invite22()
    test_ingest_fills_missing_identity()
    print("\n=== request_center 全部通过 ===")


def test_snowluma_event_22_third_party_invite():
    """SnowLuma eventType=22：user_id 是邀请人，invited_id 才是申请人。"""
    req = normalize_event({
        "post_type": "request", "request_type": "group", "sub_type": "invite",
        "group_id": 990001888, "user_id": 990000005,
        "invited_id": 111111, "comment": "",
        "flag": "slreq:1:1796212368671878:990001888:22:0",
    }, "snowluma", SELF)[0]
    check("22 → group_join", req.kind == KIND_GROUP_JOIN, req.kind)
    check("22 申请人是 invited_id", req.user_id == "111111", req.user_id)
    check("22 邀请人是 user_id", req.inviter_id == "990000005", req.inviter_id)

def test_snowluma_event_2_self_invite():
    req = normalize_event({
        "post_type": "request", "request_type": "group", "sub_type": "invite",
        "group_id": 700, "user_id": 12345, "invited_id": 999, "comment": "",
        "flag": "slreq:1:8:700:2:0",
    }, "snowluma", SELF)[0]
    check("eventType 2 → 群邀请", req.kind == KIND_GROUP_INVITE, req.kind)
    check("eventType 2 邀请人", req.user_id == "12345", req.user_id)

def test_legacy_self_invite():
    req = normalize_event({
        "post_type": "request", "request_type": "group", "sub_type": "invite",
        "group_id": 700, "user_id": 12345, "comment": "",
        "flag": "invite:700:12345",
    }, "snowluma", SELF)[0]
    check("旧 flag → 群邀请", req.kind == KIND_GROUP_INVITE, req.kind)
    check("旧 flag 邀请人", req.user_id == "12345", req.user_id)

def test_snowluma_poll_22():
    payload = {"status": "ok", "data": [{
        "group_id": 990001888, "group_name": "绿岛酒吧", "request_id": 9,
        "requester_uin": 111111, "requester_nick": "拉比",
        "invitor_uin": 990000005, "invitor_nick": "hliko",
        "message": "", "checked": False,
        "flag": "slreq:1:9:990001888:22:0",
    }]}
    req = normalize_system_msg(payload, "snowluma", SELF)[0]
    check("轮询 22 → group_join", req.kind == KIND_GROUP_JOIN, req.kind)
    check("轮询 22 申请人=requester", req.user_id == "111111", req.user_id)
    check("轮询 22 邀请人=invitor", req.inviter_id == "990000005", req.inviter_id)
    check("轮询 22 申请人昵称", req.user_name == "拉比", req.user_name)

def test_two_applicants_same_inviter_find():
    async def run():
        center = RequestCenter(tempfile.mkdtemp(prefix="qqe2_req_"))
        await center.start()
        a = QQRequest(adapter="snowluma", kind=KIND_GROUP_JOIN,
                      flag="slreq:1:1:600:22:0", user_id="111", group_id="600",
                      inviter_id="999", ts=1)
        b = QQRequest(adapter="snowluma", kind=KIND_GROUP_JOIN,
                      flag="slreq:1:2:600:22:0", user_id="222", group_id="600",
                      inviter_id="999", ts=2)
        center.ingest([a, b])
        found_a = center.find("snowluma", KIND_GROUP_JOIN, user_id="111")
        found_b = center.find("snowluma", KIND_GROUP_JOIN, user_id="222")
        check("按申请人找 a", found_a is not None and found_a.flag == a.flag)
        check("按申请人找 b", found_b is not None and found_b.flag == b.flag)
        found_f = center.find("snowluma", KIND_GROUP_JOIN, flag=b.flag)
        check("按 flag 精确找", found_f is not None and found_f.flag == b.flag)
    asyncio.run(run())

def test_migrate_old_invite22():
    async def run():
        d = tempfile.mkdtemp(prefix="qqe2_req_")
        now = int(time.time())
        old = QQRequest(adapter="snowluma", kind=KIND_GROUP_INVITE,
                        flag="slreq:1:5:600:22:0", user_id="999",
                        group_id="600", ts=now)
        keep = QQRequest(adapter="snowluma", kind=KIND_GROUP_JOIN,
                         flag="slreq:1:6:600:1:0", user_id="222",
                         group_id="600", ts=now)
        Path(d, "requests.json").write_text(json.dumps({
            "pending": [old.to_dict(), keep.to_dict()],
            "seen": {
                "snowluma|group_invite|slreq:1:5:600:22:0": now,
                "snowluma|group_join|slreq:1:6:600:1:0": now,
            },
        }), encoding="utf-8")
        center = RequestCenter(d)
        await center.start()
        kinds = {r.kind for r in center.pending("snowluma")}
        check("旧 invite22 已清理", KIND_GROUP_INVITE not in kinds, kinds)
        check("正常 join 保留", KIND_GROUP_JOIN in kinds, kinds)
        check("旧 seen 已清理",
              "snowluma|group_invite|slreq:1:5:600:22:0" not in center._seen)
    asyncio.run(run())

def test_ingest_fills_missing_identity():
    async def run():
        center = RequestCenter(tempfile.mkdtemp(prefix="qqe2_req_"))
        await center.start()
        center.ingest([QQRequest(
            adapter="snowluma", kind=KIND_GROUP_JOIN, flag="f-fill",
            user_id="", group_id="600", ts=1,
        )])
        center.ingest([QQRequest(
            adapter="snowluma", kind=KIND_GROUP_JOIN, flag="f-fill",
            user_id="111", inviter_id="999", group_id="600", ts=2,
        )])
        req = center.pending("snowluma")[0]
        check("合并补全申请人", req.user_id == "111", req.user_id)
        check("合并补全邀请人", req.inviter_id == "999", req.inviter_id)
    asyncio.run(run())

if __name__ == "__main__":
    main()


def test_snowluma_old_event_type_2_join_event():
    """旧 SnowLuma（≤2.4.0）把真加群申请标成 eventType=2：
    只要 invited_id 不是 bot 自己，就必须按加群申请处理（不能当"邀请自己"丢掉）。"""
    req = normalize_event({
        "post_type": "request", "request_type": "group", "sub_type": "invite",
        "group_id": 700, "user_id": 990000005, "invited_id": 990000003,
        "comment": "", "flag": "slreq:1:7:700:2:0",
    }, "snowluma", SELF)[0]
    check("旧版 2 + invited!=self → group_join", req.kind == KIND_GROUP_JOIN, req.kind)
    check("旧版 2 申请人=invited_id", req.user_id == "990000003", req.user_id)
    check("旧版 2 邀请人=user_id", req.inviter_id == "990000005", req.inviter_id)


def test_request_center_migrates_event_type_2_invites():
    """1.3.6 迁移：旧缓存里 kind=group_invite 且 flag eventType=2 的条目要清掉，
    下一轮轮询会按 group_join 重新入库；eventType=10 的真自邀保留。"""
    async def run():
        d = tempfile.mkdtemp(prefix="qqe2_mig_")
        path = Path(d) / "requests.json"
        now = time.time()
        path.write_text(json.dumps({
            "pending": [
                {"adapter": "snowluma", "kind": KIND_GROUP_INVITE,
                 "flag": "slreq:1:9:700:2:0", "user_id": "990000003",
                 "group_id": "700", "ts": now},
                {"adapter": "snowluma", "kind": KIND_GROUP_INVITE,
                 "flag": "slreq:1:10:700:10:0", "user_id": "12345",
                 "group_id": "700", "ts": now},
            ],
            "seen": {"snowluma|group_invite|slreq:1:9:700:2:0": now},
        }), encoding="utf-8")
        center = RequestCenter(d)
        await center.start()
        flags = {r.flag: r.kind for r in center._pending.values()}
        check("eventType=2 的误判邀请被清掉", "slreq:1:9:700:2:0" not in flags, str(flags))
        check("eventType=10 的真自邀保留",
              flags.get("slreq:1:10:700:10:0") == KIND_GROUP_INVITE, str(flags))
        check("对应 seen 也被清掉",
              "snowluma|group_invite|slreq:1:9:700:2:0" not in center._seen)
    asyncio.run(run())


def test_request_center_tolerates_odd_cache_shapes():
    """损坏/异形的 requests.json 不得让 start() 抛异常。"""
    async def run():
        d = tempfile.mkdtemp(prefix="qqe2_odd_")
        path = Path(d) / "requests.json"
        path.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
        c1 = RequestCenter(d)
        await c1.start()
        check("列表形状缓存被忽略不崩", c1._pending == {} and c1._seen == {})
        path.write_text(json.dumps({"pending": {"a": 1}, "seen": ["x"]}), encoding="utf-8")
        c2 = RequestCenter(d)
        await c2.start()
        check("字段类型异常缓存不崩", c2._pending == {} and c2._seen == {})
    asyncio.run(run())


def test_qqrequest_from_dict_coerces_bad_types():
    """坏缓存字段类型（ts 非数字 / 字段为 None / extra 非 dict）不崩。"""
    from qq_core.request_center import QQRequest
    r = QQRequest.from_dict({
        "adapter": "snowluma", "kind": KIND_GROUP_JOIN, "flag": "slreq:1:1:1:2:0",
        "user_id": None, "comment": 123, "ts": "abc", "checked": "true", "extra": "bad",
    })
    check("ts 非数字归零", r.ts == 0, r.ts)
    check("None 字段归一为空串", r.user_id == "", repr(r.user_id))
    check("数字 comment 转字符串", r.comment == "123", repr(r.comment))
    check("checked 字符串归一 bool", r.checked is True)
    check("extra 非 dict 归一为 {}", r.extra == {}, repr(r.extra))


def test_normalize_event_tolerates_bad_time():
    """事件 time 字段非数字（协议端异常）不崩，用当前时间兜底。"""
    req = normalize_event({
        "post_type": "request", "request_type": "group", "sub_type": "add",
        "group_id": 500, "user_id": 123, "time": "abc",
    }, "napcat", "999")[0]
    check("坏 time 字段不崩", req.ts > 0, req.ts)


def test_fill_from_ignored_notifies_legacy_snowluma():
    """旧版 SnowLuma 列表行缺申请人 QQ → get_group_ignored_notifies 行可补全。"""
    from qq_core.request_center import fill_from_ignored_notifies
    rows = normalize_system_msg([{
        "group_id": 990001888, "group_name": "绿岛酒吧", "request_id": 1797832968533576,
        "requester_uin": 0, "requester_nick": "", "invitor_uin": 0, "invitor_nick": "",
        "message": "", "checked": False,
        "flag": "slreq:1:1797832968533576:990001888:2:0",
    }], "snowluma", SELF)
    check("列表行缺申请人", rows and rows[0].user_id == "", str(rows))
    n = fill_from_ignored_notifies(rows, [{
        "group_id": 990001888, "request_id": 1797832968533576,
        "requester_uin": 990000003, "requester_nick": "没礼帽", "message": "让我进群",
        "flag": "slreq:1:1797832968533576:990001888:2:0",
    }])
    check("补全 1 条", n == 1, n)
    check("申请人 QQ 补全", rows[0].user_id == "990000003", rows[0].user_id)
    check("昵称补全", rows[0].user_name == "没礼帽", rows[0].user_name)
    check("验证消息补全", rows[0].comment == "让我进群", rows[0].comment)
    check("异形 rows 不崩", fill_from_ignored_notifies(rows, {"x": 1}) == 0)

def test_ingest_merges_upgraded_snowluma_flag_by_seq():
    """SnowLuma 升级后同一请求 flag eventType 2→1：按 seq 合并为一条，不重复通知。"""
    center = RequestCenter(tempfile.mkdtemp(prefix="qqe2_req_"))
    old = QQRequest(
        adapter="snowluma", kind=KIND_GROUP_JOIN,
        flag="slreq:1:1797832968533576:990001888:2:0",
        user_id="", user_name="", group_id="990001888", group_name="绿岛酒吧",
        ts=int(time.time()), source="poll",
    )
    fresh = center.ingest([old])
    assert len(fresh) == 1

    new = QQRequest(
        adapter="snowluma", kind=KIND_GROUP_JOIN,
        flag="slreq:1:1797832968533576:990001888:1:0",
        user_id="990000003", user_name="没礼帽", group_id="990001888",
        group_name="绿岛酒吧", ts=int(time.time()), source="poll",
    )
    fresh2 = center.ingest([new])
    assert fresh2 == [], fresh2                    # 不重复通知
    pend = center.pending("snowluma")
    assert len(pend) == 1, [r.flag for r in pend]   # 不并列两条
    assert pend[0].flag.endswith(":1:0")
    assert pend[0].user_id == "990000003"           # 新条带的申请人保留
