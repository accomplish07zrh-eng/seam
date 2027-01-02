"""Each engine hands off inside its own upstream ceiling."""
import json

import pytest

from seam.config import SESSION_CAPS, soft_choice, thresholds_for
from seam.isolation import _ensure_patched_codex_catalog


@pytest.mark.parametrize("engine, calls, tokens", [("codex", 111, 340_000), ("gemini", 119, 850_000)])
def test_default_handoff_follows_the_engine(engine, calls, tokens):
    t, cap = thresholds_for(engine), SESSION_CAPS[engine]
    assert (t.soft_calls, t.soft_tokens) == (calls, tokens)
    assert t.soft_calls < t.hard_calls < t.no_extra_call_calls < cap.calls
    assert t.soft_tokens < t.hard_tokens < t.no_extra_call_tokens < cap.tokens


def test_any_choice_stays_below_the_cap():
    for engine, cap in SESSION_CAPS.items():
        for calls, tokens in [(1, 1), (80, 198_000), (10_000, 10_000_000)]:
            t = thresholds_for(engine, calls, tokens)
            assert t.soft_calls < t.hard_calls < t.no_extra_call_calls < cap.calls
            assert t.soft_tokens < t.hard_tokens < t.no_extra_call_tokens < cap.tokens


def test_old_fixed_default_is_not_a_choice():
    assert soft_choice(85, 215_000) == (0, 0)
    assert soft_choice(None, None) == (0, 0)
    assert soft_choice(80, 198_000) == (80, 198_000)


def test_switching_engine_switches_limits(tmp_path):
    from seam.workspace_host import WorkspaceSupervisor
    sup = WorkspaceSupervisor(cwd=tmp_path, seam_home=tmp_path, initial_engine="codex")
    assert sup.thresholds.soft_calls == 111
    sup.engine = "gemini"
    assert sup.thresholds.soft_calls == 119


def test_existing_codex_catalog_gets_room_for_the_cap(tmp_path):
    path = tmp_path / "seam-model-catalog.json"
    path.write_text(json.dumps({"models": [{"slug": "m", "context_window": 272000, "max_context_window": 272000}]}))
    assert _ensure_patched_codex_catalog(tmp_path) == path
    model = json.loads(path.read_text())["models"][0]
    # Codex compacts at 90% of the window it believes in.
    assert model["context_window"] * 0.9 >= thresholds_for("codex").no_extra_call_tokens
    before = path.stat().st_mtime_ns
    _ensure_patched_codex_catalog(tmp_path)
    assert path.stat().st_mtime_ns == before


def test_adjusting_one_level_leaves_the_other_automatic(tmp_path, monkeypatch):
    import asyncio

    from seam.workspace_host import WorkspaceSupervisor

    sup = WorkspaceSupervisor(cwd=tmp_path, seam_home=tmp_path, initial_engine="codex")

    async def quiet():
        pass

    monkeypatch.setattr(sup, "_push_hud_state", quiet)

    async def run():
        await sup._handle_action("adjust_calls", "-5")
        assert (sup.thresholds.soft_calls, sup.thresholds.soft_tokens) == (106, 340_000)
        await sup._handle_action("adjust_tokens", "-40000")
        assert (sup.thresholds.soft_calls, sup.thresholds.soft_tokens) == (106, 300_000)
        sup.engine = "gemini"
        assert sup.thresholds.soft_calls == 106

    asyncio.run(run())
