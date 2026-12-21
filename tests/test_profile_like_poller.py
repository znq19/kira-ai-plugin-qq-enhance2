"""资料卡点赞增量轮询（SnowLuma / NapCat / LLOneBot）全路径单元测试与集成测试。"""

import asyncio
import importlib
import sys
import tempfile
import time
import types
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from qq_core.event_normalizer import E_PROFILE_LIKE_SELF, QQEvent
from qq_core.profile_like_poller import (
    BACKOFF_CAP_SECONDS,
    JITTER_RATIO,
    MIN_POLL_SECONDS,
    PARSE_ERROR,
    PARSE_OK,
    PARSE_SWITCH_LIKE_ME,
    PARSE_UNSUPPORTED,
    LikeUser,
    ProfileLikePoller,
    compute_next_delay,
    extract_profile_like_users,
)

# ==================== 1. 三家协议端响应解析 ====================


def test_parse_snowluma_payload_ignores_favorite_info():
    """SnowLuma 1.14 / 2.x：只读 voteInfo.userInfos，绝不把 favoriteInfo 当被赞。"""
    resp = {
        "status": "ok",
        "retcode": 0,
        "data": {
            "uid": "u_bot",
            "favoriteInfo": {
                "total_count": 99,
                "userInfos": [
                    {"uin": 111111, "nick": "机器人赞过的人", "count": 10, "latestTime": 1797045599}
                ],
            },
            "voteInfo": {
                "total_count": 1137,
                "new_count": 0,
                "userInfos": [
                    {"uid": "u_a", "uin": 990000001, "nick": "周武", "count": 10, "latestTime": 1797045518},
                    {"uid": "u_b", "uin": 990000010, "nick": "星辉石", "count": 20, "latestTime": 1796951562},
                    {"uid": "u_bad", "uin": 0, "nick": "无效", "count": 5, "latestTime": 1797045500},
                ],
            },
        },
    }
    res = extract_profile_like_users(resp, action_name="get_profile_like")
    assert res.status == PARSE_OK
    uins = {u.uin: u for u in res.users}
    assert set(uins.keys()) == {"990000001", "990000010"}
    assert "111111" not in uins
    assert uins["990000001"].nick == "周武"
    assert uins["990000001"].count == 10
    assert uins["990000001"].latest_time == 1797045518


def test_parse_napcat_empty_vote_info_is_ok():
    """NapCat 尚无人点赞时 voteInfo.userInfos=[] 仍为 PARSE_OK。"""
    resp = {
        "status": "ok",
        "retcode": 0,
        "data": {"voteInfo": {"total_count": 0, "userInfos": []}},
    }
    res = extract_profile_like_users(resp, action_name="get_profile_like")
    assert res.status == PARSE_OK
    assert res.users == []


def test_parse_llonebot_switches_to_get_profile_like_me():
    """LLOneBot 的 get_profile_like 返回 favoriteInfo（users 无 voteInfo）→ 触发切换，绝不误报！"""
    llbot_outgoing = {
        "status": "ok",
        "retcode": 0,
        "data": {
            "users": [
                {"uin": 999999, "nick": "机器人主动赞的人", "count": 10, "latestTime": 1797045599}
            ],
            "nextStart": -1,
        },
    }
    res = extract_profile_like_users(llbot_outgoing, action_name="get_profile_like")
    assert res.status == PARSE_SWITCH_LIKE_ME
    assert res.users == []

    # 切换到 get_profile_like_me 后正常解析 users
    llbot_incoming = {
        "status": "ok",
        "retcode": 0,
        "data": {
            "users": [
                {"uin": 990000001, "nick": "周武", "count": 5, "latestTime": 1797045600}
            ],
            "nextStart": -1,
        },
    }
    res2 = extract_profile_like_users(llbot_incoming, action_name="get_profile_like_me")
    assert res2.status == PARSE_OK
    assert len(res2.users) == 1
    assert res2.users[0].uin == "990000001"
    assert res2.users[0].count == 5


def test_parse_unsupported_and_transient_errors():
    """区分接口不支持（停用轮询）与临时错误（退避重试）。"""
    r1 = extract_profile_like_users({"status": "failed", "retcode": 1404, "message": "action not found"})
    assert r1.status == PARSE_UNSUPPORTED

    r2 = extract_profile_like_users({"status": "failed", "retcode": 100, "wording": "Unsupported action"})
    assert r2.status == PARSE_UNSUPPORTED

    r3 = extract_profile_like_users({"status": "failed", "retcode": 1200, "message": "network timeout"})
    assert r3.status == PARSE_ERROR

    r4 = extract_profile_like_users(None)
    assert r4.status == PARSE_ERROR


def test_parse_ms_timestamp_normalized():
    """毫秒时间戳自动归一化为秒。"""
    resp = {
        "status": "ok",
        "retcode": 0,
        "data": {
            "voteInfo": {
                "userInfos": [
                    {"uin": 12345, "nick": "毫秒", "count": 3, "latestTime": 1797045600000}
                ]
            }
        },
    }
    res = extract_profile_like_users(resp)
    assert res.status == PARSE_OK
    assert res.users[0].latest_time == 1797045600


# ==================== 2. 增量状态机边界 ====================


def test_poller_silent_baseline_and_incremental_deltas():
    """首轮静默建基线；后续精确计算增量、多用户并发、跳过自己。"""
    p = ProfileLikePoller()
    t0 = 1_700_000_000

    # 首轮基线：老赞绝不触发唤醒
    d0 = p.process_poll(
        "qq",
        [
            LikeUser("1001", "张三", 10, t0 - 3600),
            LikeUser("1002", "李四", 5, t0 - 7200),
            LikeUser("9999", "Bot自己", 1, t0 - 10),
        ],
        self_id="9999",
        now=t0,
    )
    assert d0 == []

    # 无变化 → 空
    d1 = p.process_poll(
        "qq",
        [
            LikeUser("1001", "张三", 10, t0 - 3600),
            LikeUser("1002", "李四", 5, t0 - 7200),
        ],
        self_id="9999",
        now=t0 + 15,
    )
    assert d1 == []

    # 张三追加 7 次（10→17），王五首次点赞 3 次，同时一名历史第 21 名老用户浮上 Top20
    d2 = p.process_poll(
        "qq",
        [
            LikeUser("1001", "张三", 17, t0 + 20),
            LikeUser("1003", "王五", 3, t0 + 25),
            LikeUser("1002", "李四", 5, t0 - 7200),
            LikeUser("1099", "历史老赞", 10, t0 - 86400),
            LikeUser("9999", "Bot自己", 5, t0 + 28),
        ],
        self_id="9999",
        now=t0 + 30,
    )
    assert [(x.uin, x.nick, x.times) for x in d2] == [
        ("1001", "张三", 7),
        ("1003", "王五", 3),
    ]

    # 历史老赞 1099 已被纳入基线；之后他再赞 2 次应能正常感知
    d3 = p.process_poll(
        "qq",
        [LikeUser("1099", "历史老赞", 12, t0 + 40)],
        self_id="9999",
        now=t0 + 45,
    )
    assert [(x.uin, x.times) for x in d3] == [("1099", 2)]


def test_poller_daily_reset_and_stale_snapshot():
    """跨天 count 重置（latestTime 前进但 count<=prev）能正常感知；过期乱序快照不回退基线。"""
    p = ProfileLikePoller()
    t0 = 1_700_000_000
    assert p.process_poll("qq", [LikeUser("1001", "张三", 10, t0 - 60)], now=t0) == []

    # 乱序过期快照（latestTime 更旧、count 更小）→ 忽略且不污染基线
    assert p.process_poll("qq", [LikeUser("1001", "张三", 4, t0 - 120)], now=t0 + 15) == []
    # 下轮恢复到 10 也不应误报 +6
    assert p.process_poll("qq", [LikeUser("1001", "张三", 10, t0 - 60)], now=t0 + 30) == []

    # 跨天重置：次日张三点 4 下（count=4 <= 10，但 latestTime 前进）→ 精确报告 +4
    d = p.process_poll("qq", [LikeUser("1001", "张三", 4, t0 + 86400)], now=t0 + 86405)
    assert [(x.uin, x.times) for x in d] == [("1001", 4)]


def test_poller_memory_cap_evicts_oldest():
    """每适配器记忆上限有界，淘汰最旧 latestTime。"""
    p = ProfileLikePoller(max_tracked_per_adapter=40)
    t0 = 1_700_000_000
    users = [LikeUser(str(2000 + i), f"u{i}", 1, t0 - 1000 + i) for i in range(60)]
    p.process_poll("qq", users, now=t0)
    st = p._states["qq"]
    assert len(st.seen) == 40
    assert "2059" in st.seen
    assert "2000" not in st.seen


# ==================== 3. 原生推送自动停用与双向去重 ====================


def test_native_push_disables_polling_immediately_and_blocks_inflight():
    """收到原生推送后彻底停用该适配器轮询，在途轮询返回也绝不重复唤醒。"""
    p = ProfileLikePoller()
    t0 = 1_700_000_000
    assert p.is_polling_active("napcat") is True
    assert p.process_poll("napcat", [LikeUser("1001", "张三", 10, t0 - 60)], now=t0) == []

    # 原生推送到达（张三 +5）
    eff = p.record_push("napcat", "1001", 5, now=t0 + 10)
    assert eff == 5
    assert p.is_polling_active("napcat") is False
    assert p.should_poll("napcat", now_mono=999999.0) is False

    # 在途轮询随后返回 count=15 → 因已切原生推送，直接返回空列表（零重复）
    assert p.process_poll("napcat", [LikeUser("1001", "张三", 15, t0 + 10)], now=t0 + 10.1) == []


def test_poll_first_then_push_arrives_dedups_exact_count():
    """临界竞态：轮询先抓到 +5，20ms 后原生推送才到 +5 → 扣减为 0 不重复；后续再赞 +3 正常放行。"""
    p = ProfileLikePoller()
    t0 = 1_700_000_000
    assert p.process_poll("napcat", [LikeUser("1001", "张三", 10, t0 - 60)], now=t0) == []

    # 轮询先看到 +5
    d = p.process_poll("napcat", [LikeUser("1001", "张三", 15, t0 + 15)], now=t0 + 15.0)
    assert [(x.uin, x.times) for x in d] == [("1001", 5)]

    # 50ms 后原生推送到达（同一笔 +5）→ 停用轮询 + 扣重返回 0
    assert p.record_push("napcat", "1001", 5, now=t0 + 15.05) == 0
    assert p.is_polling_active("napcat") is False

    # 1 秒后用户又点了 +3 → 额度已清零，完整放行 +3
    assert p.record_push("napcat", "1001", 3, now=t0 + 16.0) == 3


def test_poll_first_partial_then_larger_push_preserves_remainder():
    """轮询先抓到 +5，原生推送汇总到 +8 → 只补差额 +3（合起来正好 8）。"""
    p = ProfileLikePoller()
    t0 = 1_700_000_000
    p.process_poll("napcat", [LikeUser("1001", "张三", 10, t0 - 60)], now=t0)
    d = p.process_poll("napcat", [LikeUser("1001", "张三", 15, t0 + 15)], now=t0 + 15.0)
    assert d[0].times == 5
    assert p.record_push("napcat", "1001", 8, now=t0 + 15.1) == 3


# ==================== 4. 退避上限 60s 与 ±10% 抖动 ====================


def test_backoff_cap_and_jitter_bounds():
    """正常 ±10% 抖动；失败 2×→4× 上限 60s；恢复后立即复位。"""
    assert JITTER_RATIO == 0.10
    assert BACKOFF_CAP_SECONDS == 60
    assert MIN_POLL_SECONDS == 5

    # rng=0.0 → 0.9×; rng=0.5 → 1.0×; rng=1.0 → 1.1×
    assert abs(compute_next_delay(15, 0, rng=lambda: 0.0) - 13.5) < 1e-6
    assert abs(compute_next_delay(15, 0, rng=lambda: 0.5) - 15.0) < 1e-6
    assert abs(compute_next_delay(15, 0, rng=lambda: 1.0) - 16.5) < 1e-6

    # 失败退避：15 → 30 → 60 → 60（不超 60s 上限）
    assert abs(compute_next_delay(15, 1, rng=lambda: 0.5) - 30.0) < 1e-6
    assert abs(compute_next_delay(15, 2, rng=lambda: 0.5) - 60.0) < 1e-6
    assert abs(compute_next_delay(15, 5, rng=lambda: 0.5) - 60.0) < 1e-6

    # 用户配大间隔（如 90s）时退避不缩水
    assert abs(compute_next_delay(90, 1, rng=lambda: 0.5) - 180.0) < 1e-6

    # 状态机多适配器独立退避 & 成功后复位
    p = ProfileLikePoller(rng=lambda: 0.5)
    d_fail1 = p.record_failure("sl_bad", 15, now_mono=100.0)
    d_fail2 = p.record_failure("sl_bad", 15, now_mono=130.0)
    d_ok = p.record_success("sl_good", 15, now_mono=100.0)
    assert abs(d_fail1 - 30.0) < 1e-6
    assert abs(d_fail2 - 60.0) < 1e-6
    assert abs(d_ok - 15.0) < 1e-6
    # sl_good 115.0 到期，不被 sl_bad (190.0) 拖慢
    assert abs(p.next_sleep_seconds(["sl_bad", "sl_good"], 15, now_mono=100.0) - 15.0) < 1e-6
    # sl_bad 恢复后立即回到 15s
    d_rec = p.record_success("sl_bad", 15, now_mono=190.0)
    assert abs(d_rec - 15.0) < 1e-6


def test_bot_instance_replacement_resets_adapter_state():
    """WebUI 重建适配器（bot 实例换新）时重置旧协议探测/推送标记，防止切换协议端后失效。"""
    p = ProfileLikePoller()
    b1 = object()
    b2 = object()
    assert p.sync_bot_instance("qq", b1) is False
    p.record_push("qq", "1001", 1)
    assert p.is_polling_active("qq") is False
    assert p.sync_bot_instance("qq", b1) is False
    assert p.is_polling_active("qq") is False
    # 换成新 bot 实例（例如 NapCat 改配为 SnowLuma）
    assert p.sync_bot_instance("qq", b2) is True
    assert p.is_polling_active("qq") is True
    assert p.action_for("qq") == "get_profile_like"


# ==================== 5. 插件级集成测试（main.py + WakeScheduler） ====================


def _load_plugin_class():
    """加载 QQEnhance2Plugin（兼容独立 stub 与真实框架环境）。"""
    pkg_name = "kira_qq_enhance2_poll_test"
    if pkg_name not in sys.modules:
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(ROOT)]
        sys.modules[pkg_name] = pkg
    mod = importlib.import_module(f"{pkg_name}.main")
    return mod.QQEnhance2Plugin


class _FakeBot:
    def __init__(self, self_id: str, responder):
        self.self_id = self_id
        self.calls: list[tuple[str, dict]] = []
        self._responder = responder

    async def send_action(self, action: str, params: dict):
        self.calls.append((action, dict(params)))
        return await self._responder(action, params)


class _FakeAdapter:
    def __init__(self, name: str, self_id: str, responder):
        self.name = name
        self.platform = "QQ"
        self.config = {"bot_pid": self_id}
        self.info = types.SimpleNamespace(name=name, platform="QQ", config=self.config, enabled=True)
        self.bot = _FakeBot(self_id, responder)


class _FakeCtx:
    def __init__(self, adapters: dict, data_dir: str):
        self._adapters = adapters
        self._data_dir = data_dir
        self.config = {}
        self.published = []
        self.adapter_mgr = types.SimpleNamespace(
            get_adapters=lambda: dict(self._adapters),
            get_adapter=lambda n: self._adapters.get(n),
        )
        self.event_bus = types.SimpleNamespace(publish=self._publish)
        self.session_mgr = types.SimpleNamespace(get_sessions=self._get_sessions)

    async def _publish(self, ev):
        self.published.append(ev)

    async def _get_sessions(self, include_content=False):
        return []

    def get_plugin_data_dir(self):
        return self._data_dir


def test_plugin_snowluma_poll_end_to_end_and_lifecycle():
    """SnowLuma 端到端：首轮静默 → 新增点赞走同一唤醒/会话路由 → 生命周期无泄漏。"""
    PluginCls = _load_plugin_class()

    async def run():
        now_i = int(time.time())
        state = {
            "users": [
                {"uin": 990000001, "nick": "周武", "count": 10, "latestTime": now_i - 300},
            ]
        }

        async def responder(action, params):
            if action == "get_profile_like":
                assert params == {"start": 0, "count": 20}
                return {"status": "ok", "retcode": 0, "data": {"voteInfo": {"userInfos": list(state["users"])}}}
            return {"status": "ok", "retcode": 0, "data": {}}

        ada = _FakeAdapter("snow", "990000012", responder)
        with tempfile.TemporaryDirectory(prefix="qqe2_like_poll_") as td:
            ctx = _FakeCtx({"snow": ada}, td)
            plugin = PluginCls(ctx, {
                "wake_profile_like": True,
                "profile_like_poll_seconds": 5,
                "profile_like_merge_window_seconds": 1,
                "request_poll_seconds": 0,
            })
            assert plugin.profile_like_poll_seconds == 5
            await plugin.initialize()
            assert plugin._profile_like_poll_task is not None
            assert not plugin._profile_like_poll_task.done()

            # 记住周武最近活跃在群 990001888
            plugin._remember_session("snow", "990000001", "snow:gm:990001888", spoke=True)

            # 替换 wake_scheduler.on_profile_like 以精确断言传入事件
            captured: list[QQEvent] = []

            async def capture_like(ev: QQEvent):
                captured.append(ev)
                return True

            plugin.wake_scheduler.on_profile_like = capture_like

            # 第 1 次扫描：静默建基线，不唤醒
            await plugin._scan_profile_likes(force=True)
            assert captured == []

            # 周武又点了 10 下 + 新用户星辉石点了 3 下
            state["users"] = [
                {"uin": 990000001, "nick": "周武", "count": 20, "latestTime": int(time.time())},
                {"uin": 990000010, "nick": "星辉石", "count": 3, "latestTime": int(time.time()) + 1},
            ]
            await plugin._scan_profile_likes(force=True)
            assert len(captured) == 2

            by_actor = {ev.actor: ev for ev in captured}
            # 周武落到最近活跃群，次数=10，昵称自带
            assert by_actor["990000001"].sid == "snow:gm:990001888"
            assert by_actor["990000001"].actor_name == "周武"
            assert by_actor["990000001"].extra["times"] == 10
            # 星辉石无近期群聊 → 回退私聊，次数=3
            assert by_actor["990000010"].sid == "snow:dm:990000010"
            assert by_actor["990000010"].actor_name == "星辉石"
            assert by_actor["990000010"].extra["times"] == 3

            # 重复 initialize 不产生第二个轮询任务
            first_task = plugin._profile_like_poll_task
            await plugin.initialize()
            assert plugin._profile_like_poll_task is first_task

            # terminate 干净取消任务并清空状态
            await plugin.terminate()
            assert plugin._profile_like_poll_task is None
            assert first_task.done()
            assert plugin.profile_like_poller._states == {}

    asyncio.run(run())


def test_plugin_llonebot_auto_switch_never_misreports_outgoing_likes():
    """LLOneBot 集成：首次调 get_profile_like 识别 users 无 voteInfo → 自动切 get_profile_like_me。"""
    PluginCls = _load_plugin_class()

    async def run():
        now_i = int(time.time())
        incoming = [{"uin": 990000001, "nick": "周武", "count": 5, "latestTime": now_i - 100}]

        async def responder(action, params):
            if action == "get_profile_like":
                # LLOneBot 返回的是 bot 主动赞过的人（绝不能误报！）
                return {
                    "status": "ok",
                    "retcode": 0,
                    "data": {"users": [{"uin": 888888, "nick": "机器人赞过的人", "count": 20, "latestTime": now_i + 5}]},
                }
            if action == "get_profile_like_me":
                return {"status": "ok", "retcode": 0, "data": {"users": list(incoming)}}
            return {"status": "ok", "retcode": 0, "data": {}}

        ada = _FakeAdapter("llbot", "990000012", responder)
        with tempfile.TemporaryDirectory(prefix="qqe2_llbot_poll_") as td:
            ctx = _FakeCtx({"llbot": ada}, td)
            plugin = PluginCls(ctx, {"profile_like_poll_seconds": 15, "request_poll_seconds": 0})
            await plugin.initialize()
            captured = []

            async def capture_like(ev):
                captured.append(ev)

            plugin.wake_scheduler.on_profile_like = capture_like

            # 首轮：自动探测并切换到 get_profile_like_me，静默建基线
            await plugin._scan_profile_likes(force=True)
            assert [a for a, _ in ada.bot.calls] == ["get_profile_like", "get_profile_like_me"]
            assert captured == []

            # 第二轮：直接走 get_profile_like_me，不再调 get_profile_like
            incoming[0]["count"] = 8
            incoming[0]["latestTime"] = int(time.time()) + 10
            await plugin._scan_profile_likes(force=True)
            assert [a for a, _ in ada.bot.calls] == [
                "get_profile_like",
                "get_profile_like_me",
                "get_profile_like_me",
            ]
            assert len(captured) == 1
            assert captured[0].actor == "990000001"
            assert captured[0].extra["times"] == 3

            await plugin.terminate()

    asyncio.run(run())


def test_plugin_napcat_native_push_stops_polling_and_dedups():
    """多适配器（NapCat + SnowLuma）：NapCat 收到原生推送后立刻停轮询，SnowLuma 继续正常轮询。"""
    PluginCls = _load_plugin_class()

    async def run():
        now_i = int(time.time())
        nap_users = [{"uin": 990000001, "nick": "周武", "count": 10, "latestTime": now_i - 60}]
        sl_users = [{"uin": 990000010, "nick": "星辉石", "count": 5, "latestTime": now_i - 60}]

        async def nap_resp(action, params):
            return {"status": "ok", "retcode": 0, "data": {"voteInfo": {"userInfos": list(nap_users)}}}

        async def sl_resp(action, params):
            return {"status": "ok", "retcode": 0, "data": {"voteInfo": {"userInfos": list(sl_users)}}}

        ada_nap = _FakeAdapter("napcat", "10001", nap_resp)
        ada_sl = _FakeAdapter("snow", "10002", sl_resp)
        with tempfile.TemporaryDirectory(prefix="qqe2_multi_poll_") as td:
            ctx = _FakeCtx({"napcat": ada_nap, "snow": ada_sl}, td)
            plugin = PluginCls(ctx, {"profile_like_poll_seconds": 15, "request_poll_seconds": 0})
            await plugin.initialize()
            captured = []

            async def capture_like(ev):
                captured.append(ev)

            plugin.wake_scheduler.on_profile_like = capture_like

            # 首轮建基线
            await plugin._scan_profile_likes(force=True)
            assert len(ada_nap.bot.calls) == 1
            assert len(ada_sl.bot.calls) == 1

            # NapCat 收到原生推送 → 自动停用 napcat 的轮询
            push_ev = QQEvent(
                eid="p1",
                etype=E_PROFILE_LIKE_SELF,
                sid="napcat:dm:None",
                ts=now_i + 5,
                actor="990000001",
                actor_name="周武",
                extra={"times": 4},
            )
            ok = await plugin._dispatch_profile_like("napcat", push_ev, raw={}, source="push")
            assert ok is True
            assert len(captured) == 1
            assert plugin.profile_like_poller.is_polling_active("napcat") is False
            assert plugin.profile_like_poller.is_polling_active("snow") is True

            # 下一轮扫描：napcat 彻底跳过（0 新增调用），snow 正常感知新赞
            sl_users[0]["count"] = 9
            sl_users[0]["latestTime"] = int(time.time()) + 5
            await plugin._scan_profile_likes(force=True)
            assert len(ada_nap.bot.calls) == 1  # 不再调用 NapCat！
            assert len(ada_sl.bot.calls) == 2
            assert len(captured) == 2
            assert captured[1].actor == "990000010"
            assert captured[1].extra["times"] == 4

            await plugin.terminate()

    asyncio.run(run())


def test_plugin_config_disabled_and_min_clamp():
    """profile_like_poll_seconds=0 或 wake_profile_like=False 不起任务；1~4 秒钳制到 5 秒。"""
    PluginCls = _load_plugin_class()

    async def run():
        with tempfile.TemporaryDirectory(prefix="qqe2_cfg_poll_") as td:
            ctx = _FakeCtx({}, td)

            p_zero = PluginCls(ctx, {"profile_like_poll_seconds": 0, "request_poll_seconds": 0})
            await p_zero.initialize()
            assert p_zero._profile_like_poll_task is None
            await p_zero.terminate()

            p_off = PluginCls(ctx, {"wake_profile_like": False, "profile_like_poll_seconds": 15, "request_poll_seconds": 0})
            await p_off.initialize()
            assert p_off._profile_like_poll_task is None
            await p_off.terminate()

            p_clamp = PluginCls(ctx, {"profile_like_poll_seconds": 2, "request_poll_seconds": 0})
            assert p_clamp.profile_like_poll_seconds == MIN_POLL_SECONDS
            await p_clamp.initialize()
            assert p_clamp._profile_like_poll_task is not None
            await p_clamp.terminate()

    asyncio.run(run())


def test_plugin_unsupported_stops_and_transient_error_recovers_silently():
    """不支持接口自动停用；临时超时/断线退避后恢复，首次成功仍静默建基线不误报旧赞。"""
    PluginCls = _load_plugin_class()

    async def run():
        now_i = int(time.time())
        fail_first = {"n": 2}

        async def unsup_resp(action, params):
            return {"status": "failed", "retcode": 1404, "message": "action not found"}

        async def flaky_resp(action, params):
            if fail_first["n"] > 0:
                fail_first["n"] -= 1
                raise TimeoutError("ws timeout")
            return {
                "status": "ok",
                "retcode": 0,
                "data": {
                    "voteInfo": {
                        "userInfos": [
                            {"uin": 990000001, "nick": "周武", "count": 10, "latestTime": now_i - 500}
                        ]
                    }
                },
            }

        ada_u = _FakeAdapter("oldbot", "10001", unsup_resp)
        ada_f = _FakeAdapter("snow", "10002", flaky_resp)
        with tempfile.TemporaryDirectory(prefix="qqe2_err_poll_") as td:
            ctx = _FakeCtx({"oldbot": ada_u, "snow": ada_f}, td)
            plugin = PluginCls(ctx, {"profile_like_poll_seconds": 15, "request_poll_seconds": 0})
            await plugin.initialize()
            captured = []

            async def capture_like(ev):
                captured.append(ev)

            plugin.wake_scheduler.on_profile_like = capture_like

            # 第 1 次：oldbot 报不支持→停用；snow 超时→fail_count=1
            await plugin._scan_profile_likes(force=True)
            assert plugin.profile_like_poller.is_polling_active("oldbot") is False
            assert plugin.profile_like_poller._states["snow"].fail_count == 1
            assert len(ada_u.bot.calls) == 1

            # 第 2 次：oldbot 不再调用；snow 再超时→fail_count=2
            await plugin._scan_profile_likes(force=True)
            assert len(ada_u.bot.calls) == 1
            assert plugin.profile_like_poller._states["snow"].fail_count == 2

            # 第 3 次：snow 恢复成功 → fail_count 复位为 0，且首次成功仍为静默基线（不误报旧赞）
            await plugin._scan_profile_likes(force=True)
            assert plugin.profile_like_poller._states["snow"].fail_count == 0
            assert plugin.profile_like_poller._states["snow"].initialized is True
            assert captured == []

            await plugin.terminate()

    asyncio.run(run())


def test_plugin_poll_missing_nick_resolves_and_respects_dm_only():
    """轮询接口缺 nick 时走 NameResolver 补全；profile_like_dm_only=True 固定落私聊。"""
    PluginCls = _load_plugin_class()

    async def run():
        now_i = int(time.time())
        users = [{"uin": 990000001, "nick": "", "count": 5, "latestTime": now_i - 60}]

        async def responder(action, params):
            return {"status": "ok", "retcode": 0, "data": {"voteInfo": {"userInfos": list(users)}}}

        ada = _FakeAdapter("snow", "990000012", responder)
        with tempfile.TemporaryDirectory(prefix="qqe2_nick_poll_") as td:
            ctx = _FakeCtx({"snow": ada}, td)
            plugin = PluginCls(ctx, {
                "profile_like_poll_seconds": 15,
                "profile_like_dm_only": True,
                "request_poll_seconds": 0,
            })
            await plugin.initialize()
            plugin._remember_session("snow", "990000001", "snow:gm:990001888", spoke=True)

            resolved_calls = []

            async def fake_resolve(adapter, adapter_name, gid, uid):
                resolved_calls.append((adapter_name, gid, uid))
                return "补全昵称周武"

            plugin.name_resolver.resolve = fake_resolve
            captured = []

            async def capture_like(ev):
                captured.append(ev)

            plugin.wake_scheduler.on_profile_like = capture_like

            await plugin._scan_profile_likes(force=True)
            users[0]["count"] = 8
            users[0]["latestTime"] = int(time.time()) + 5
            await plugin._scan_profile_likes(force=True)

            assert len(captured) == 1
            assert captured[0].sid == "snow:dm:990000001"  # dm_only 生效
            assert captured[0].actor_name == "补全昵称周武"
            assert captured[0].extra["times"] == 3
            assert resolved_calls == [("snow", "", "990000001")]

            await plugin.terminate()

    asyncio.run(run())


def test_plugin_hot_disable_reenable_and_ws_hot_recovery():
    """热停用/热恢复适配器、WS 断线快速跳过、重连收到消息后立即热恢复，普通报错不破坏退避。"""
    PluginCls = _load_plugin_class()

    async def run():
        now_i = int(time.time())
        users = [{"uin": 990000001, "nick": "周武", "count": 10, "latestTime": now_i - 60}]

        async def responder(action, params):
            return {"status": "ok", "retcode": 0, "data": {"voteInfo": {"userInfos": list(users)}}}

        ada = _FakeAdapter("snow", "990000012", responder)
        # 模拟真实 NapCatWebSocketClient 的 websocket / login_success_event / shutdown_event
        ada.bot.websocket = object()
        ada.bot.login_success_event = asyncio.Event()
        ada.bot.login_success_event.set()
        ada.bot.shutdown_event = asyncio.Event()

        with tempfile.TemporaryDirectory(prefix="qqe2_hot_rec_") as td:
            ctx = _FakeCtx({"snow": ada}, td)
            plugin = PluginCls(ctx, {"profile_like_poll_seconds": 15, "request_poll_seconds": 0})
            await plugin.initialize()
            captured = []

            async def capture_like(ev):
                captured.append(ev)

            plugin.wake_scheduler.on_profile_like = capture_like

            # 1. 建基线
            await plugin._scan_profile_likes(force=True)
            assert len(ada.bot.calls) == 1
            assert captured == []

            # 2. 模拟 SnowLuma WS 断线（websocket=None）→ 快速跳过不发 send_action，记为 disconnect
            ada.bot.websocket = None
            await plugin._scan_profile_likes(force=True)
            assert len(ada.bot.calls) == 1  # 未盲目调用 send_action
            st = plugin.profile_like_poller._states["snow"]
            assert st.fail_count == 1
            assert st.last_fail_was_disconnect is True

            # 3. SnowLuma 重连并收到任意消息 → 立刻唤醒热恢复，且期间新增点赞被抓到
            ada.bot.websocket = object()
            users[0]["count"] = 14
            users[0]["latestTime"] = int(time.time()) + 5
            plugin._notify_profile_like_adapter_activity("snow")
            assert plugin._profile_like_wake_event.is_set() is True
            assert st.last_fail_was_disconnect is False
            assert st.next_due == 0.0
            # 非 force 扫描也应立即执行（因为 next_due 已归零）
            await plugin._scan_profile_likes(force=False)
            assert len(ada.bot.calls) == 2
            assert st.fail_count == 0
            assert len(captured) == 1
            assert captured[0].extra["times"] == 4

            # 4. 普通接口异常（非断线）→ 收到消息绝不打破指数退避（防忙循环）
            plugin.profile_like_poller.record_failure("snow", 15, is_disconnect=False, now_mono=1000.0)
            plugin._profile_like_wake_event.clear()
            plugin._notify_profile_like_adapter_activity("snow")
            assert plugin._profile_like_wake_event.is_set() is False

            # 5. 热停用适配器（WebUI 关闭该适配器）→ 清理状态，0 次多余调用
            ctx._adapters.clear()
            await plugin._scan_profile_likes(force=True)
            assert "snow" not in plugin._adapters
            assert "snow" not in plugin.profile_like_poller._states

            # 6. 热重新启用适配器（新实例）→ 晚绑定唤醒、静默重建基线、随后感知新赞
            ada2 = _FakeAdapter("snow", "990000012", responder)
            ctx._adapters["snow"] = ada2
            plugin._notify_profile_like_adapter_activity("snow")
            assert plugin._profile_like_wake_event.is_set() is True
            await plugin._scan_profile_likes(force=False)
            assert len(ada2.bot.calls) == 1
            assert len(captured) == 1  # 重启基线静默，不重报旧赞
            users[0]["count"] = 16
            users[0]["latestTime"] = int(time.time()) + 10
            await plugin._scan_profile_likes(force=True)
            assert len(captured) == 2
            assert captured[1].extra["times"] == 2

            await plugin.terminate()

    asyncio.run(run())


def test_plugin_hot_config_reload_and_expired_credits_pruned():
    """热更改配置（重启重载 15→5→0→15）无残留任务；过期轮询去重额度在无新赞时也能回收。"""
    PluginCls = _load_plugin_class()

    async def run():
        with tempfile.TemporaryDirectory(prefix="qqe2_hot_cfg_") as td:
            ctx = _FakeCtx({}, td)

            # 15s → 重载到 5s → 重载到 0（关闭）→ 重载回 15s
            for poll_sec, expect_task in [(15, True), (5, True), (0, False), (15, True)]:
                p = PluginCls(ctx, {"profile_like_poll_seconds": poll_sec, "request_poll_seconds": 0})
                await p.initialize()
                t = p._profile_like_poll_task
                if expect_task:
                    assert t is not None and not t.done()
                else:
                    assert t is None
                await p.terminate()
                assert p._profile_like_poll_task is None
                if t is not None:
                    assert t.done()

        # 过期 poll_credits 回收测试
        poller = ProfileLikePoller()
        t0 = 1_700_000_000.0
        poller.process_poll("qq", [LikeUser("1001", "张三", 10, int(t0 - 60))], now=t0)
        deltas = poller.process_poll("qq", [LikeUser("1001", "张三", 15, int(t0 + 15))], now=t0 + 15)
        assert len(deltas) == 1
        assert "1001" in poller._states["qq"].poll_credits
        # 30 秒后无新赞轮询一次 → 过期额度被自动清理
        assert poller.process_poll("qq", [LikeUser("1001", "张三", 15, int(t0 + 15))], now=t0 + 45) == []
        assert poller._states["qq"].poll_credits == {}

    asyncio.run(run())
