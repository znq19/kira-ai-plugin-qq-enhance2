"""poke_action_text 默认值一次性迁移（纯逻辑）。"""

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from qq_core.migrations import migrate_poke_action_default  # noqa: E402


def test_false_to_true_and_saved():
    data_dir = Path(tempfile.mkdtemp(prefix="qqe2_mig_"))
    cfg = {"poke_action_text": False}
    saved = []
    changed = migrate_poke_action_default(
        cfg, data_dir, lambda k, v: saved.append((k, v)))
    assert changed is True
    assert cfg["poke_action_text"] is True
    assert saved == [("poke_action_text", True)]
    state = json.loads((data_dir / "migrations.json").read_text(encoding="utf-8"))
    assert state.get("poke_action_text_default_true")


def test_missing_key_also_migrates():
    data_dir = Path(tempfile.mkdtemp(prefix="qqe2_mig_"))
    cfg = {}
    saved = []
    changed = migrate_poke_action_default(cfg, data_dir, lambda k, v: saved.append(k))
    assert changed is True
    assert cfg["poke_action_text"] is True
    assert saved == ["poke_action_text"]


def test_only_once_user_can_turn_off():
    data_dir = Path(tempfile.mkdtemp(prefix="qqe2_mig_"))
    cfg = {"poke_action_text": False}
    migrate_poke_action_default(cfg, data_dir, lambda k, v: None)

    # 用户之后手动关掉，不应再被强制改回
    cfg["poke_action_text"] = False
    saved = []
    changed = migrate_poke_action_default(cfg, data_dir, lambda k, v: saved.append(k))
    assert changed is False
    assert cfg["poke_action_text"] is False
    assert saved == []


def test_already_true_no_save():
    data_dir = Path(tempfile.mkdtemp(prefix="qqe2_mig_"))
    cfg = {"poke_action_text": True}
    saved = []
    changed = migrate_poke_action_default(cfg, data_dir, lambda k, v: saved.append(k))
    assert changed is False
    assert saved == []
    assert (data_dir / "migrations.json").exists()


def test_initialize_migrates_old_config(tmp_path, monkeypatch):
    """真实初始化路径：旧配置文件 false → true，并写回文件。"""
    try:
        import core.plugin.manager as pm  # noqa: F401
    except Exception:
        import pytest
        pytest.skip("需要真实 KiraAI 框架")

    import asyncio
    import json as _json

    monkeypatch.setattr(pm, "PLUGIN_CONFIG_DIR", tmp_path)
    from core.plugin.plugin_context import PluginContext
    data_dir = tmp_path / "plugin_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        PluginContext, "get_plugin_data_dir", lambda self: data_dir)
    cfg_path = tmp_path / "kira-ai-plugin-qq-enhance2.json"
    cfg_path.write_text(_json.dumps({"poke_action_text": False}), encoding="utf-8")

    from tests.real_adapter import make_real_adapter
    from tests.test_request_integration import build_plugin

    async def run():
        adapter, _, _ = make_real_adapter(
            self_id="990000002", adapter_name="napcat", nicknames={})
        inst, _ = await build_plugin(adapter, {})
        try:
            assert inst.poke_action_text is True
        finally:
            await inst.terminate()

    asyncio.run(run())
    saved = _json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved.get("poke_action_text") is True
