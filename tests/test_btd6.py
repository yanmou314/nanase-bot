import asyncio
import logging
import os
import time
from datetime import datetime, timedelta, timezone

import pytest
from conftest import FinishedException, GroupMessageEvent, MessageSegment

from helpers import load_plugin
import sys

# 移除缓存的旧模块，确保测试反映最新的插件代码
sys.modules.pop("plugin_btd6", None)
btd6 = load_plugin("btd6")

NOW = 1_787_000_000_000  # 固定"当前时间"（毫秒）
DAY = 86_400_000


def _clear_all_caches():
    btd6._cache.clear()
    btd6._stale.clear()
    btd6._stale_at.clear()
    btd6._stale_served.clear()
    btd6._cache_sizes.clear()
    btd6._lb_next_cache.clear()
    btd6._refresh_fail_counts.clear()
    btd6._refreshing.clear()
    btd6._refresh_tasks.clear()
    btd6._asset_mem.clear()
    btd6._game_mem.clear()
    btd6._ui_mem.clear()
    btd6._odyssey_thumb_mem.clear()
    btd6._cooldowns.clear()


@pytest.fixture(autouse=True)
def _clear_cache():
    _clear_all_caches()
    yield
    _clear_all_caches()


@pytest.fixture(autouse=True)
def _no_render(monkeypatch):
    """默认禁用图片渲染，处理器统一走文本兜底，测试不依赖 weasyprint 是否安装。"""

    async def broken(prefix, html_fn):
        raise RuntimeError("renderer disabled in tests")

    monkeypatch.setattr(btd6.cards, "_render_card", broken)


def _ev(text: str) -> GroupMessageEvent:
    return GroupMessageEvent(plain=text, user_id=1, group_id=100, message=[])


RACE_ACTIVE = {
    "id": "r1", "name": "Test Race ", "start": NOW - DAY,
    "end": NOW + 2 * DAY + 3_600_000, "totalScores": 36745,
    "leaderboard": "https://lb.test/race", "metadata": "https://meta.test/race",
}
BOSS_UPCOMING = {
    "id": "b1", "name": "Phayze30", "bossType": "phayze",
    "start": NOW + 3 * DAY, "end": NOW + 10 * DAY,
    "totalScores_standard": 9278, "totalScores_elite": 3884,
    "normalScoringType": "GameTime", "eliteScoringType": "LeastTiers",
    "leaderboard_standard_players_1": "https://lb.test/boss/std",
    "leaderboard_elite_players_1": "https://lb.test/boss/elite",
    "metadataStandard": "https://meta.test/boss/std", "metadataElite": "https://meta.test/boss/elite",
}
CT_ACTIVE = {
    "id": "c1", "start": NOW - 3_600_000, "end": NOW + 5 * DAY,
    "totalScores_player": 13671, "totalScores_team": 4484,
    "leaderboard_player": "https://lb.test/ct/player", "leaderboard_team": "https://lb.test/ct/team",
}


# ---------------- 时间与状态 ----------------

def test_fmt_remaining():
    assert btd6.fmt_remaining(2 * DAY + 3 * 3_600_000) == "2天3小时"
    assert btd6.fmt_remaining(5 * 3_600_000 + 30 * 60_000) == "5小时30分"
    assert btd6.fmt_remaining(90 * 60_000) == "1小时30分"
    assert btd6.fmt_remaining(-1000) == "0分钟"


def test_event_status_line_states():
    active = {"start": NOW - 60_000, "end": NOW + 90_000}
    assert "剩余" in btd6.event_status_line(active, NOW) and "结束" in btd6.event_status_line(active, NOW)
    future = {"start": NOW + 3_600_000, "end": NOW + 2 * 3_600_000}
    assert "后开始" in btd6.event_status_line(future, NOW)
    past = {"start": NOW - 7200_000, "end": NOW - 3600_000}
    assert "已于" in btd6.event_status_line(past, NOW)


def test_pick_active_next_fallback():
    items = [RACE_ACTIVE]
    assert btd6.pick_active(items, NOW) is RACE_ACTIVE
    assert btd6.pick_active(items, NOW + 99 * DAY) is None
    upcoming = [dict(RACE_ACTIVE, start=NOW + 5 * DAY, end=NOW + 6 * DAY)]
    assert btd6.pick_next(upcoming, NOW) is upcoming[0]
    assert btd6.fallback_latest(upcoming) is upcoming[0]
    assert btd6.fallback_latest([]) is None
    assert btd6.pick_next([], NOW) is None


# ---------------- 分数格式化 ----------------

def test_fmt_score_game_time():
    assert btd6.fmt_score("GameTime", 118300) == "01:58.30"


def test_fmt_score_least_cash_and_tiers():
    assert btd6.fmt_score("LeastCash", 12345) == "$12,345"
    assert btd6.fmt_score("LeastTiers", 7.0) == "7"


def test_fmt_score_raw_and_invalid():
    assert btd6.fmt_score(None, 12345) == "12,345"
    assert btd6.fmt_score("", 0) == "0"
    assert btd6.fmt_score("GameTime", "abc") == "abc"


# ---------------- 活动总览 ----------------

def test_build_overview_sections():
    text = btd6.build_overview([RACE_ACTIVE], [BOSS_UPCOMING], [CT_ACTIVE], NOW)
    assert "🎮 BTD6 当前活动" in text
    assert "「Test Race」" in text and "36,745" in text
    assert "「Phayze30」" in text and "（菲茨）" in text
    assert "后开始" in text  # Boss 未开始 → 显示预告倒计时
    assert "标准模式 最快用时 · 精英模式 最少升级" in text
    assert "个人 13,671 · 战队 4,484" in text
    # 外部内容不应出现 CQ 码字符
    assert "[" not in text.replace("「", "").replace("」", "")


def test_race_overview_empty():
    # 空数据场景由 build_overview 输出"暂无"；单场文本统一经 _single_event_text
    lines = btd6._single_event_text(RACE_ACTIVE, "race", NOW)
    assert "「Test Race」" in lines[0] and "36,745" in lines[2]
    ended = dict(RACE_ACTIVE, start=NOW - 9 * DAY, end=NOW - 8 * DAY)
    assert "已于" in "\n".join(btd6._single_event_text(ended, "race", NOW))


def test_single_event_text_rush_branch():
    """Boss Rush 不再落入 CT 分支：输出名称 + 起止时间线。"""
    rush = {"id": "rush1", "name": "A Boss Rush Event", "type": "bossRush",
            "start": NOW - DAY, "end": NOW + DAY}
    lines = btd6._single_event_text(rush, "rush", NOW)
    joined = "\n".join(lines)
    assert "Boss 竞速冲刺" in joined
    assert "剩余" in joined and "结束" in joined
    assert "争夺领土" not in joined
    # 未知名称回退为 Boss Rush 前缀 + 原名
    custom = dict(rush, name="Custom Rush Name")
    assert "Boss Rush「Custom Rush Name」" in "\n".join(btd6._single_event_text(custom, "rush", NOW))
    # 总览分类含 rush 时不再显示成 CT
    text = btd6.build_overview([RACE_ACTIVE], [], [], NOW, [], [rush])
    assert "争夺领土（CT）" not in text
    assert "Boss 竞速冲刺" in text


def test_single_event_text_social_collectable_branch():
    """回归：social/collectable 分支此前写在 CT 兜底 return 之后不可达，
    总览文本把社交赛季/收集活动误渲染成"争夺领土"。"""
    soc = {"id": "ss1", "name": "A Social Season Event",
           "start": NOW - DAY, "end": NOW + DAY}
    joined = "\n".join(btd6._single_event_text(soc, "social", NOW))
    assert "社交赛季" in joined
    assert "争夺领土" not in joined
    col_ev = {"id": "ce1", "name": "A Collectables Event",
              "description": "Collect instas", "start": NOW - DAY, "end": NOW + DAY}
    joined2 = "\n".join(btd6._single_event_text(col_ev, "collectable", NOW))
    assert "收集活动" in joined2 and "Collect instas" in joined2
    assert "争夺领土" not in joined2
    # 总览分类含 social/collectable 时不再显示成 CT
    text = btd6.build_overview([RACE_ACTIVE], [], [], NOW,
                               [], [], [soc], [col_ev])
    assert "争夺领土（CT）" not in text
    assert "社交赛季" in text and "收集活动" in text


def test_classify_overview_ended_not_truncated():
    """分类层不再截断已结束列表（截断职责移至展示层 ENDED_SHOW）。"""
    races = [dict(RACE_ACTIVE, id=f"r{i}", start=NOW - (i + 2) * DAY, end=NOW - (i + 1) * DAY)
             for i in range(12)]
    _, _, ended = btd6._classify_overview_events(races, [], [], NOW)
    assert len(ended) == 12
    text = btd6.build_overview(races, [], [], NOW)
    assert f"最近 {btd6.ENDED_SHOW} 场" in text


# ---------------- 规则渲染 ----------------

META = {
    "name": "Test Race", "map": "ThreeMinesAround",
    "difficulty": "Medium", "mode": "Reverse",
    "startingCash": 650, "lives": 200, "startRound": 1, "endRound": 80,
    "maxTowers": 9999, "maxParagons": 0,
    "disableMK": True, "disablePowers": False,
    "_bloonModifiers": {
        "speedMultiplier": 1.5, "moabSpeedMultiplier": 1,
        "healthMultipliers": {"bloons": 1, "moabs": 2, "boss": 1},
        "allCamo": False, "allRegen": False,
    },
    "_towers": [
        {"tower": "ChosenPrimaryHero", "max": 0},
        {"tower": "Alchemist", "max": 1},
        {"tower": "Dart Monkey", "max": 0},
        {"tower": "Monkey Village", "max": -1, "path1NumBlockedTiers": 3},
        {"tower": "Etienne", "max": 99, "isHero": True},
        {"tower": "Quincy", "max": 0, "isHero": True},
    ],
}


def test_format_rules_full():
    text = btd6.format_rules(META, "🏁 竞赛")
    assert "竞赛「Test Race」规则" in text
    assert "地图：三圈矿道｜难度：中等｜模式：反向" in text
    assert "初始资金 650｜❤️ 生命 200｜回合 1–80" in text
    assert "塔位上限 无限制｜禁止 Paragon" in text
    assert "禁用：猴子知识" in text
    assert "气球速度 ×1.5" in text and "MOAB血量 ×2" in text
    assert "塔禁用" not in text  # 整塔禁用的猴子直接不显示
    assert "飞镖猴" not in text  # 被禁塔名不得出现在任何行
    assert "塔限购：炼金术士×1" in text
    assert "路径限制：猴村（路1禁3层）" in text
    assert "英雄限定：艾蒂安" in text
    assert "ChosenPrimaryHero" not in text  # 内部占位符不外显
    assert "昆西" not in text  # 被禁英雄不进限定名单


def test_daily_monkey_grid_hides_banned_towers():
    """每日挑战卡：max=0（整塔禁用）的猴子直接不显示，可用塔正常带角标。"""
    meta = {"_towers": [
        {"tower": "DartMonkey", "max": 0},   # 禁用 → 不显示
        {"tower": "Alchemist", "max": 1},    # 限购 → 正常显示
    ]}
    html = btd6._daily_monkey_grid(meta)
    assert "飞镖猴" not in html
    assert "禁用" not in html
    assert "炼金术士" in html


def test_bloon_mod_lines_default_silent():
    assert btd6.bloon_mod_lines({"speedMultiplier": 1, "healthMultipliers": {}}) == []
    mods = {"speedMultiplier": 2, "allCamo": True, "allRegen": True}
    joined = "；".join(btd6.bloon_mod_lines(mods))
    assert "气球速度 ×2" in joined and "全体隐身" in joined and "全体再生" in joined


def test_tower_cn_handles_api_camel_case():
    assert btd6.tower_cn("BananaFarm") == "香蕉农场"
    assert btd6.tower_cn("Banana Farm") == "香蕉农场"
    assert btd6.tower_cn("Ezili") == "伊兹莉"
    assert btd6.tower_cn("UnknownTower") == "UnknownTower"


def test_tower_limit_lines_caps_long_lists():
    towers = [{"tower": f"T{i}", "max": 1} for i in range(10)]
    lines = btd6.tower_limit_lines(towers)
    assert len(lines) == 1 and "…等10项" in lines[0]
    # 整塔禁用（max=0）的猴子直接不显示
    banned_only = [{"tower": f"T{i}", "max": 0} for i in range(10)]
    assert btd6.tower_limit_lines(banned_only) == []


# ---------------- 参数解析 ----------------

def test_parse_kind():
    assert btd6.parse_kind(["竞赛", "15"]) == "race"
    assert btd6.parse_kind(["RACE"]) == "race"
    assert btd6.parse_kind(["boss"]) == "boss"
    assert btd6.parse_kind(["领土", "战队"]) == "ct"
    assert btd6.parse_kind(["abc"]) is None
    assert btd6.parse_kind([]) is None


def test_parse_variant():
    assert btd6.parse_variant(["精英"], default="standard") == "elite"
    assert btd6.parse_variant(["Elite"], default="standard") == "elite"
    assert btd6.parse_variant(["战队"], default="player") == "team"
    assert btd6.parse_variant(["zzz"], default="standard") == "standard"


def test_parse_rows():
    assert btd6.parse_rows(["15"]) == 15
    assert btd6.parse_rows(["999"]) == btd6.MAX_ROWS
    assert btd6.parse_rows(["0"]) == 1
    assert btd6.parse_rows(["abc"]) == btd6.DEFAULT_ROWS


# ---------------- fetch 缓存 ----------------

def test_fetch_body_uses_cache(monkeypatch):
    def _boom(t):
        raise AssertionError("缓存命中时不应发起请求")

    monkeypatch.setattr(btd6.nkapi, "get_http_client", _boom)
    url = "https://data.ninjakiwi.com/btd6/races"
    btd6._cache_put(url, {"ok": 1})
    assert asyncio.run(btd6.fetch_body(url)) == {"ok": 1}


def test_fetch_body_serves_stale_and_marks(monkeypatch):
    """缓存过期时返回 stale 旧数据，并标记供 _stale_warn 提示；刷新成功后标记清除。"""
    url = btd6.URL_RACES
    btd6._stale[url] = {"old": 1}
    btd6._stale_at[url] = time.monotonic() - 100

    async def fake_refresh(u):
        btd6._cache_put(u, {"new": 2})

    monkeypatch.setattr(btd6.nkapi, "_refresh_url", fake_refresh)

    async def main():
        body = await btd6.fetch_body(url)
        await asyncio.sleep(0.01)  # 让后台刷新任务执行
        return body

    assert asyncio.run(main()) == {"old": 1}
    assert 0 <= btd6._stale_age(url) < 60
    # 后台刷新成功写入新数据 → 过期标记清除、缓存更新
    assert btd6._cache_get(url) == {"new": 2}
    assert url not in btd6._stale_served


def test_stale_age_and_warn():
    url = btd6.URL_RACES
    assert btd6._stale_age(url) is None  # 从未写入
    btd6._cache_put(url, {"x": 1})
    assert 0 <= btd6._stale_age(url) < 60
    assert btd6._stale_warn(url) == ""
    btd6._stale_at[url] = time.monotonic() - 25 * 3600  # 模拟 24h+ 未刷新
    assert btd6._stale_warn(url) == ""  # 未实际以 stale 响应时不提示
    btd6._stale_served.add(url)
    assert "24+" in btd6._stale_warn(url)
    assert btd6._stale_warn(btd6.URL_BOSSES) == ""  # 其他 URL 不受影响


def test_json_cache_byte_budget(monkeypatch):
    """JSON body 缓存有总字节上限，超限从最旧淘汰。"""
    monkeypatch.setattr(btd6.nkapi, "MAX_JSON_MEM_BYTES", 1000)
    for i in range(10):
        btd6._cache_put(f"https://data.ninjakiwi.com/x{i}", {"pad": "a" * 400})
    total = sum(btd6._cache_sizes.values())
    assert total <= 1000
    assert len(btd6._cache) < 10


def test_safe_logs_warning(caplog):
    async def boom():
        raise RuntimeError("boom")

    async def main():
        return await btd6._safe(boom(), "unit")

    with caplog.at_level(logging.WARNING):
        assert asyncio.run(main()) is None
    assert any("btd6 optional call failed" in r.message and "[unit]" in r.message
               for r in caplog.records)


def test_refresh_url_failure_counted(monkeypatch, caplog):
    async def broken(url, timeout):
        raise RuntimeError("down")

    monkeypatch.setattr(btd6.nkapi, "_http_get", broken)
    url = btd6.URL_RACES
    before = btd6._refresh_fail_counts.get(url, 0)
    with caplog.at_level(logging.WARNING):
        asyncio.run(btd6._refresh_url(url))
    assert btd6._refresh_fail_counts[url] == before + 1
    assert any("后台刷新失败" in r.message for r in caplog.records)


def test_refresh_url_log_masks_oak_in_exception(monkeypatch, caplog):
    """OAK 等同账号凭证绝不进日志：httpx 异常消息内含完整 oak URL 时必须脱敏。"""

    async def broken(url, timeout):
        raise RuntimeError("Client error '404 Not Found' for url "
                           "'https://data.ninjakiwi.com/btd6/save/oak_0123456789abcdef'")

    monkeypatch.setattr(btd6.nkapi, "_http_get", broken)
    url = btd6.nkapi.URL_SAVE + "oak_0123456789abcdef"
    with caplog.at_level(logging.WARNING):
        asyncio.run(btd6._refresh_url(url))
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "oak_0123456789abcdef" not in text
    assert "oak_***" in text


def test_fetch_leaderboard_paginated_page_cap(monkeypatch):
    """rows 超大时页数硬上限仍为 LB_MAX_PAGE，不得随 rows 放大（防御纵深）。"""
    nk = btd6.nkapi
    chain_len = 50  # next 链比上限长：上限失效（旧 max 写法 rows=10000 时）会走满 50 页
    visited = []

    async def fake_fetch(url):
        visited.append(url)
        return []  # 每页 0 条：诱使一直翻页

    monkeypatch.setattr(nk, "fetch_body", fake_fetch)
    start = "https://data.ninjakiwi.com/btd6/races/leaderboard?page=0"
    with nk._cache_lock:
        saved_next = dict(nk._lb_next_cache)
        nk._lb_next_cache.clear()
        for i in range(chain_len):
            nk._lb_next_cache[f"https://data.ninjakiwi.com/btd6/races/leaderboard?page={i}"] = \
                f"https://data.ninjakiwi.com/btd6/races/leaderboard?page={i + 1}"
    try:
        result = asyncio.run(nk.fetch_leaderboard_paginated(start, 10000))
    finally:
        with nk._cache_lock:
            nk._lb_next_cache.clear()
            nk._lb_next_cache.update(saved_next)
    assert result == []                        # 每页 0 条，entries 为空
    assert len(visited) == nk.LB_MAX_PAGE      # 走满 20 页硬上限即停


def test_rushgen_constants_validation(caplog):
    """rushdata.json 结构校验：关键字段缺失时 warning。"""
    rg = btd6.rushgen
    with caplog.at_level(logging.WARNING):
        rg._validate_constants({})
    assert any("缺少关键字段" in r.message for r in caplog.records)
    with caplog.at_level(logging.WARNING):
        rg._validate_constants({"bossRush": {"StageScores": []}})
    assert any("RandomSettings" in r.message for r in caplog.records)
    # 真实数据文件无告警
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        rg._validate_constants(rg.load_constants())
    assert not caplog.records


# ---------------- 处理器 ----------------

def _fake_fetch_factory(bodies_by_url, calls=None):
    async def fake_fetch(url):
        if calls is not None:
            calls.append(url)
        return bodies_by_url[url]

    return fake_fetch


def test_handler_help(monkeypatch):
    with pytest.raises(FinishedException):
        asyncio.run(btd6.help_cmd.handlers[0](_ev(".btd6")))
    assert str(btd6.help_cmd.finished[-1]) == btd6.HELP_TEXT  # 渲染被禁用 → 文本兜底


def test_handler_events_overview(monkeypatch):
    calls = []
    bodies = {btd6.URL_RACES: [RACE_ACTIVE], btd6.URL_BOSSES: [BOSS_UPCOMING], btd6.URL_CT: [CT_ACTIVE]}
    monkeypatch.setattr(btd6.nkapi, "fetch_body", _fake_fetch_factory(bodies, calls))
    with pytest.raises(FinishedException):
        asyncio.run(btd6.events_cmd.handlers[0](_ev(".btd6活动")))
    seg = btd6.events_cmd.finished[-1]
    assert isinstance(seg, MessageSegment) and seg.type == "text"
    text = str(seg)
    assert "Test Race" in text and "Phayze30" in text and "争夺领土" in text
    assert {btd6.URL_RACES, btd6.URL_BOSSES, btd6.URL_CT} <= set(calls)


def test_handler_events_failure(monkeypatch):
    # 取数层 _safe 兜底后，上游全挂不再抛错：渲染「暂无」空总览（handlers 的报错分支仅兜底真异常）
    async def broken(url):
        raise RuntimeError("down")

    monkeypatch.setattr(btd6.nkapi, "fetch_body", broken)
    with pytest.raises(FinishedException):
        asyncio.run(btd6.events_cmd.handlers[0](_ev(".btd6活动")))
    text = str(btd6.events_cmd.finished[-1])
    assert "BTD6 当前活动" in text and "暂无" in text


def test_handler_leaderboard_race(monkeypatch):
    entries = [
        {"displayName": "ISAB", "score": 118300},
        {"displayName": "<b>注入</b>", "score": 119017},
        {"displayName": "third", "score": 120000},
    ]
    bodies = {
        btd6.URL_RACES: [RACE_ACTIVE],
        RACE_ACTIVE["leaderboard"]: entries,
    }
    monkeypatch.setattr(btd6.nkapi, "fetch_body", _fake_fetch_factory(bodies))
    with pytest.raises(FinishedException):
        asyncio.run(btd6.lb_cmd.handlers[0](_ev(".btd6排行 竞赛")))
    text = str(btd6.lb_cmd.finished[-1])
    assert "🥇 ISAB — 01:58.30" in text
    assert "🥈 <b>注入</b> — 01:59.01" in text
    assert "third" in text  # 默认前50，3条全部展示
    # 毫秒级分差在格式化后仍可分辨（118300 vs 119017）


def test_handler_leaderboard_race_page(monkeypatch):
    entries_p1 = [{"displayName": f"p1_{i}", "score": 100000 + i} for i in range(50)]
    entries_p2 = [{"displayName": f"p2_{i}", "score": 200000 + i} for i in range(5)]
    bodies = {
        btd6.URL_RACES: [RACE_ACTIVE],
        RACE_ACTIVE["leaderboard"]: entries_p1,
        RACE_ACTIVE["leaderboard"] + "?page=2": entries_p2,
    }
    monkeypatch.setattr(btd6.nkapi, "fetch_body", _fake_fetch_factory(bodies))
    with pytest.raises(FinishedException):
        asyncio.run(btd6.lb_cmd.handlers[0](_ev(".btd6排行 竞赛 P2")))
    text = str(btd6.lb_cmd.finished[-1])
    assert "第2页" in text
    assert "p2_0" in text
    assert "p1_0" not in text


def test_handler_leaderboard_rank_returns_player(monkeypatch):
    pid2 = "b" * 40
    entries = [
        {"displayName": "first", "score": 118300, "profile": "https://data.ninjakiwi.com/btd6/users/" + "a" * 40},
        {"displayName": "second", "score": 119017, "profile": "https://data.ninjakiwi.com/btd6/users/" + pid2},
        {"displayName": "third", "score": 120000, "profile": "https://data.ninjakiwi.com/btd6/users/" + "c" * 40},
    ]
    player_body = {
        "displayName": "second", "rank": 99, "veteranRank": 10, "followers": 123,
        "mostExperiencedMonkey": "DartMonkey", "highestRound": 100, "achievements": 10,
        "bloonsPopped": {"bloonsPopped": 1000}, "gameplay": {"highestRoundCHIMPS": 10},
    }
    bodies = {
        btd6.URL_RACES: [RACE_ACTIVE],
        RACE_ACTIVE["leaderboard"]: entries,
        btd6.URL_USERS + pid2: player_body,
    }
    monkeypatch.setattr(btd6.nkapi, "fetch_body", _fake_fetch_factory(bodies))
    with pytest.raises(FinishedException):
        asyncio.run(btd6.lb_cmd.handlers[0](_ev(".btd6排行 竞赛 2")))
    text = str(btd6.lb_cmd.finished[-1])
    assert "第 2 名" in text
    assert "second" in text


def test_parse_lb_page_and_rank():
    assert btd6.parse_lb_page(["P2"]) == 2
    assert btd6.parse_lb_page(["p", "2"]) == 2
    assert btd6.parse_lb_page(["p2"]) == 2
    assert btd6.parse_lb_page(["竞赛", "P3"]) == 3
    assert btd6.parse_lb_page(["竞速"]) is None
    assert btd6.parse_lb_rank(["7"]) == 7
    assert btd6.parse_lb_rank(["P2"]) is None
    assert btd6.parse_lb_rank(["p", "2"]) is None
    assert btd6.parse_lb_rank(["竞速", "7"]) == 7


def test_handler_leaderboard_boss_elite(monkeypatch):
    calls = []
    bodies = {
        btd6.URL_BOSSES: [BOSS_UPCOMING],
        BOSS_UPCOMING["leaderboard_elite_players_1"]: [{"displayName": "top1", "score": 42}],
    }
    monkeypatch.setattr(btd6.nkapi, "fetch_body", _fake_fetch_factory(bodies, calls))
    with pytest.raises(FinishedException):
        asyncio.run(btd6.lb_cmd.handlers[0](_ev(".btd6排行 boss 精英")))
    assert BOSS_UPCOMING["leaderboard_elite_players_1"] in calls
    text = str(btd6.lb_cmd.finished[-1])
    assert "精英排行榜（最少升级）" in text and "🥇 top1 — 42" in text


def test_handler_leaderboard_usage_when_no_kind(monkeypatch):
    with pytest.raises(FinishedException):
        asyncio.run(btd6.lb_cmd.handlers[0](_ev(".btd6排行")))
    assert btd6.lb_cmd.finished[-1] == btd6.LB_USAGE


def test_handler_leaderboard_failure(monkeypatch):
    async def broken(url):
        raise RuntimeError("down")

    monkeypatch.setattr(btd6.nkapi, "fetch_body", broken)
    with pytest.raises(FinishedException):
        asyncio.run(btd6.lb_cmd.handlers[0](_ev(".btd6排行 竞赛")))
    assert "获取 BTD6 排行榜失败" in str(btd6.lb_cmd.finished[-1])


def test_handler_rules_race_and_boss(monkeypatch):
    """规则拆分后：.btd6竞速 只出竞赛规则；带 boss 参数回提示；.btd6boss 出双卡。"""
    boss_meta = dict(META, name="Phayze30")
    bodies = {
        btd6.URL_RACES: [RACE_ACTIVE],
        RACE_ACTIVE["metadata"]: META,
        btd6.URL_BOSSES: [BOSS_UPCOMING],
        BOSS_UPCOMING["metadataStandard"]: boss_meta,
        BOSS_UPCOMING["metadataElite"]: boss_meta,
    }
    monkeypatch.setattr(btd6.nkapi, "fetch_body", _fake_fetch_factory(bodies))
    with pytest.raises(FinishedException):
        asyncio.run(btd6.rules_cmd.handlers[0](_ev(".btd6竞速")))
    assert "竞赛「Test Race」规则" in str(btd6.rules_cmd.finished[-1])
    btd6._cooldowns.clear()
    with pytest.raises(FinishedException):
        asyncio.run(btd6.rules_cmd.handlers[0](_ev(".btd6竞速 boss 精英")))
    assert "已拆分" in str(btd6.rules_cmd.finished[-1])
    btd6._cooldowns.clear()
    # .btd6boss：标准+精英并排合卡（单卡 finish；渲染禁用 → 文本兜底含两套规则）
    with pytest.raises(FinishedException):
        asyncio.run(btd6.boss_cmd.handlers[0](_ev(".btd6boss")))
    finished = str(btd6.boss_cmd.finished[-1])
    assert "Boss「Phayze30」标准+精英规则" in finished
    assert "Boss·标准「Phayze30」规则" in finished
    assert "Boss·精英「Phayze30」规则" in finished


def test_handler_rules_non_race_redirects_without_fetch(monkeypatch):
    """规则拆分后：.btd6竞速 带非 race 参数只回提示，不请求任何接口。"""
    calls = []

    async def fail_fetch(url):
        calls.append(url)
        raise AssertionError(f"不应请求 {url}")

    monkeypatch.setattr(btd6.nkapi, "fetch_body", fail_fetch)
    with pytest.raises(FinishedException):
        asyncio.run(btd6.rules_cmd.handlers[0](_ev(".btd6竞速 领土")))
    assert "已拆分" in str(btd6.rules_cmd.finished[-1])
    assert not calls


def test_validate_url_allows_nk_and_rejects_other_hosts():
    assert btd6._validate_url("https://data.ninjakiwi.com/btd6/races")
    assert btd6._validate_url("https://static-api.nkstatic.com/image.webp")
    for url in ("http://data.ninjakiwi.com/x", "https://example.com/x",
                "https://data.ninjakiwi.com:443/x", "https://user@data.ninjakiwi.com/x"):
        with pytest.raises(ValueError):
            btd6._validate_url(url)


def test_tower_icon_rejects_path_like_names(monkeypatch, tmp_path):
    monkeypatch.setattr(btd6.assets, "GAME_ASSET_DIR", str(tmp_path))
    btd6._game_mem.clear()
    assert btd6._tower_icon("../secret", True) == ""
    assert btd6._tower_icon("<x>", False) == ""


def test_player_html_escapes_profile_fields():
    p = {"displayName": "ok", "rank": "<b>1</b>", "veteranRank": "<i>2</i>",
         "followers": "<script>", "mostExperiencedMonkey": "<x>"}
    html = btd6.player_html({"p": p})
    assert "&lt;b&gt;1&lt;/b&gt;" in html
    assert "&lt;i&gt;2&lt;/i&gt;" in html
    assert "&lt;script&gt;" in html
    assert "<script>" not in html


def test_cooldown_is_scoped_and_rejects_repeated_request():
    event = _ev(".btd6")
    assert btd6._cooldown_remaining(event, "help", "default") == 0
    assert btd6._cooldown_remaining(event, "help", "default") >= 1
    assert btd6._cooldown_remaining(event, "events", "default") == 0


def test_help_html_lists_all_commands():
    html = btd6.help_html()
    for cmd in (".活动", ".竞速", ".排行", ".每日", ".远征", ".ct", ".rush",
                ".收集", ".玩家"):
        assert cmd in html
    assert "活动" in html and "排行与档案" in html
    assert "chip" in html and "hdesc" in html


# ---------------- 图片卡片 ----------------

def test_handler_sends_image_when_render_ok(monkeypatch, tmp_path):
    card = tmp_path / "card.png"
    card.write_bytes(b"PNG")

    async def fake_render(prefix, html_fn):
        assert prefix
        return str(card)

    monkeypatch.setattr(btd6.cards, "_render_card", fake_render)
    bodies = {
        btd6.URL_RACES: [RACE_ACTIVE],
        btd6.URL_BOSSES: [BOSS_UPCOMING],
        btd6.URL_CT: [CT_ACTIVE],
    }
    monkeypatch.setattr(btd6.nkapi, "fetch_body", _fake_fetch_factory(bodies))
    with pytest.raises(FinishedException):
        asyncio.run(btd6.events_cmd.handlers[0](_ev(".btd6活动")))
    seg = btd6.events_cmd.finished[-1]
    assert isinstance(seg, MessageSegment) and seg.type == "image"
    # 处理器发送 Path(path).as_uri()：与本地 card 的 file URI 全等（跨平台，Windows 下不含反斜杠）
    assert seg.data["file"] == card.as_uri()


def test_overview_html_escapes_and_sections():
    evil_race = dict(RACE_ACTIVE, name="<img src=x onerror=1>")
    data = {"races": [evil_race], "bosses": [BOSS_UPCOMING], "cts": [CT_ACTIVE], "now": NOW}
    # Ensure the plugin is the latest version (helpers.load_plugin already reloads)
    import sys
    sys.modules.pop("plugin_btd6", None)
    import helpers
    helpers.load_plugin("btd6")
    html = btd6.overview_html(data)
    # Debug: check classification
    ongoing, upcoming, ended = btd6._classify_overview_events(data["races"], data["bosses"], data["cts"], data["now"])
    assert len(ongoing) > 0 or len(upcoming) > 0, f"No events classified: ongoing={len(ongoing)} upcoming={len(upcoming)} ended={len(ended)}"
    assert "&lt;img src=x" in html and "<img src=x" not in html
    # boss 名称：经 i18n.boss_cn 统一为官方简体译名（去掉迭代编号后主名展示）
    assert "菲茨" in html
    # 状态以中文文案渲染：race 进行中 / boss 即将开始 / ct 已结束
    assert "进行中" in html and "即将开始" in html and "已结束" in html
    # 日期渲染为 YYYY-MM-DD
    assert "2026-" in html
    # 不含命令提示
    assert ".btd6规则" not in html and ".btd6排行" not in html


def test_leaderboard_html_rows_and_escape():
    col = {
        "head": "🏁 竞赛「<b>注入</b>」排行榜",
        "status": "⏱ 剩余 1小时",
        "entries": [(1, "ISAB", "1:58.300"), (2, "<script>", "$12")],
    }
    html = btd6.leaderboard_html(col)
    assert "ISAB" in html and "1:58.300" in html
    assert "&lt;script&gt;" in html and "<script>" not in html
    assert "1:58.300" in html


def test_leaderboard_html_empty_variant():
    col = {"empty": "⚠️ 该活动暂无此模式的排行榜"}
    html = btd6.leaderboard_html(col)
    assert "暂无此模式的排行榜" in html


def test_rules_html_grid_and_escape(monkeypatch, tmp_path):
    gdir = tmp_path / "game"
    gdir.mkdir()
    (gdir / "000-Alchemist.webp").write_bytes(b"w")
    (gdir / "000-MonkeyVillage.webp").write_bytes(b"w")
    (gdir / "QuincyPortrait.webp").write_bytes(b"w")
    (gdir / "CorvusPortrait.webp").write_bytes(b"w")
    (gdir / "SilasPortrait.webp").write_bytes(b"w")
    monkeypatch.setattr(btd6.assets, "GAME_ASSET_DIR", str(gdir))
    btd6._game_mem.clear()
    meta = dict(META)
    meta["_towers"] = [
        {"tower": "DartMonkey", "max": 0},                       # 禁用 → 直接移除
        {"tower": "Alchemist", "max": 1},
        {"tower": "MonkeyVillage", "max": -1, "path1NumBlockedTiers": 3},
        {"tower": "Quincy", "max": 0, "isHero": True},            # 禁用英雄 → 移除
        {"tower": "Silas", "max": 99, "isHero": True},            # 独立英雄 → 本名展示
        {"tower": "CorvusDecryptor", "max": 99, "isHero": True},  # 皮肤英雄 → 基础立绘·皮肤
        {"tower": "<x>", "max": 2},
    ]
    html = btd6.rules_html({
        "prefix": "🏁 竞赛", "meta": meta, "scoring_cn": "最快用时",
        "map_img": "", "side_img": "", "ev": dict(RACE_ACTIVE),
    })
    assert "猴子限制" in html and "mkgrid" in html
    assert "飞镖猴" not in html and "昆西" not in html  # 禁用的塔/英雄不出现
    assert "✕" not in html  # 不再使用打叉样式
    assert "×1" in html
    assert "2-5-5" in html  # 路1禁3层 → 可升到 2 层，其余 5
    # Silas 已是独立英雄（9/3 移出皮肤表）显示本名；CorvusDecryptor 仍是科沃斯皮肤
    assert "塞拉斯" in html
    assert "科沃斯·皮肤" in html
    assert "&lt;x&gt;" in html and "<x>" not in html  # 无立绘的塔退化为文字并转义
    assert "初始资金" in html and "最快用时" in html and "气球强化" in html
    assert "已结束" in html and "2026/08/" in html  # 活动时间与状态徽章（样例活动相对真实时钟已过期）


def test_path_max_txt():
    assert btd6._path_max_txt({}) == "5-5-5"
    assert btd6._path_max_txt({1: 2, 2: 3, 3: 2}) == "3-2-3"
    assert btd6._path_max_txt({2: 5}) == "5-0-5"


def test_tower_icon_mapping(monkeypatch, tmp_path):
    gdir = tmp_path / "game"
    gdir.mkdir()
    (gdir / "000-Wizard.webp").write_bytes(b"w")
    (gdir / "SaudaPortrait.webp").write_bytes(b"w")
    monkeypatch.setattr(btd6.assets, "GAME_ASSET_DIR", str(gdir))
    btd6._game_mem.clear()
    assert "data:image/webp" in btd6._tower_icon("WizardMonkey", False)  # 特例映射
    assert "data:image/webp" in btd6._tower_icon("Sauda", True)
    assert btd6._tower_icon("UnknownTower", False) == ""
    assert btd6._tower_icon("Nobody", True) == ""


# ---------------- 每日挑战 / 远征 / 玩家档案 ----------------

def test_fmt_cn_num():
    assert btd6.fmt_cn_num(1884842684) == "18.8亿"
    assert btd6.fmt_cn_num(9409863) == "941万"
    assert btd6.fmt_cn_num(5971) == "5,971"
    assert btd6.fmt_cn_num(0) == "0"
    assert btd6.fmt_cn_num(None) == "0"
    assert btd6.fmt_cn_num("abc") == "abc"


def test_extract_player_id():
    url = "https://data.ninjakiwi.com/btd6/users/9ce9468ad6c2ffad1c168e1f0e20e521cd0c1bedc813d03d"
    assert btd6._extract_player_id(url) == "9ce9468ad6c2ffad1c168e1f0e20e521cd0c1bedc813d03d"
    assert btd6._extract_player_id("9ce9468ad6c2ffad1c168e1f0e20e521cd0c1bedc813d03d") == \
        "9ce9468ad6c2ffad1c168e1f0e20e521cd0c1bedc813d03d"
    assert btd6._extract_player_id("") == ""
    assert btd6._extract_player_id("hello 12345") == ""


def test_daily_prefix():
    assert btd6._daily_prefix("Standard 2936: Shadow's Challenge", False) == "每日标准·第2936期"
    assert btd6._daily_prefix("Advanced 2923: X's Challenge", True) == "每日高级·第2923期"
    assert btd6._daily_prefix("Weird", False) == "每日标准"


def test_daily_pick_window_boundary(monkeypatch):
    """回归：每日窗口 = 发行日 16:00 → 次日 16:00（用户实测口径）。

    id 后缀 = 窗口起始日；选期目标 = (now − 16h) 的日期——
    now ≥ 16:00 命中今日缀（新期刚开），now < 16:00 命中昨日缀（进行中）。
    createdAt 字段是滚动占位值，与窗口无关， fixture 里刻意全部置同值证明不依赖它。
    """
    cst = timezone(timedelta(hours=8))
    items = [
        {"name": "Standard 2955: next's Challenge", "id": "rot295520260913",
         "createdAt": 1790000000000, "metadata": "https://meta/2955"},
        {"name": "Standard 2954: gamer_rat's Challenge", "id": "rot295420260912",
         "createdAt": 1790000000000, "metadata": "https://meta/2954"},
        {"name": "Standard 2953: FrostElite7399's Challenge", "id": "rot295320260911",
         "createdAt": 1790000000000, "metadata": "https://meta/2953"},
        {"name": "Advanced 2941: TopHero8383's Challenge", "id": "adv294120260912",
         "createdAt": 1790000000000, "metadata": "https://meta/a2941"},
        {"name": "Advanced 2940: new's Challenge", "id": "adv294020260911",
         "createdAt": 1790000000000, "metadata": "https://meta/a2940"},
    ]
    # 09-12 16:00：窗口切换瞬间 → 命中今日缀 2954（新期刚开）
    now_ms = int(datetime(2026, 9, 12, 16, 0, tzinfo=cst).timestamp() * 1000)
    assert btd6._daily_issue_date(now_ms) == "20260912"
    assert btd6._daily_pick(items, "Standard", now_ms)["id"] == "rot295420260912"
    assert btd6._daily_pick(items, "Advanced", now_ms)["id"] == "adv294120260912"
    # 09-12 08:00：< 16:00 → 目标后缀为昨日(0911)，进行中的一期是 2953
    early_ms = int(datetime(2026, 9, 12, 8, 0, tzinfo=cst).timestamp() * 1000)
    assert btd6._daily_issue_date(early_ms) == "20260911"
    assert btd6._daily_pick(items, "Standard", early_ms)["id"] == "rot295320260911"
    # 09-12 23:45：仍命中今日缀 2954
    eve_ms = int(datetime(2026, 9, 12, 23, 45, tzinfo=cst).timestamp() * 1000)
    assert btd6._daily_pick(items, "Standard", eve_ms)["id"] == "rot295420260912"
    # 09-13 10:00：< 16:00 → 目标仍为昨日(0912)，直接命中 2954
    next_ms = int(datetime(2026, 9, 13, 10, 0, tzinfo=cst).timestamp() * 1000)
    assert btd6._daily_issue_date(next_ms) == "20260912"
    assert btd6._daily_pick(items, "Standard", next_ms)["id"] == "rot295420260912"
    # 09-13 16:00：窗口切换 → 命中今日缀 2955（新期刚开）
    late_ms = int(datetime(2026, 9, 13, 16, 0, tzinfo=cst).timestamp() * 1000)
    assert btd6._daily_issue_date(late_ms) == "20260913"
    assert btd6._daily_pick(items, "Standard", late_ms)["id"] == "rot295520260913"
    # 09-13 16:00 且后缀 0913 缺号（NK 未生成）→ 兜底取后缀 ≤ 目标的最新一期 2954
    items_no13 = [x for x in items if x["id"] != "rot295520260913"]
    assert btd6._daily_pick(items_no13, "Standard", late_ms)["id"] == "rot295420260912"

    meta = {"name": "Today's Challenge", "mapURL": "", "map": ""}
    bodies = {
        btd6.URL_DAILY: items,
        "https://meta/2954": meta,
        "https://meta/a2941": meta,
    }
    monkeypatch.setattr(btd6.nkapi, "fetch_body", _fake_fetch_factory(bodies))
    # 09-12 16:00：窗口切换瞬间 → 进行中的一期是 2954（新期刚开）
    col = asyncio.run(btd6.collect_daily(False, now_ms))
    assert col["prefix"] == "每日标准·第2954期"
    adv = asyncio.run(btd6.collect_daily(True, now_ms))
    assert adv["prefix"] == "每日高级·第2941期"


def test_reward_txt():
    assert btd6._reward_txt(["MonkeyMoney:100", "Power:TechBot"]) == "猴币×100、力量·TechBot"
    assert btd6._reward_txt([]) == "无"


def test_odyssey_upgrade_caps():
    # 英雄固定满级，不显示升级上限
    assert btd6._odyssey_upgrade_caps({"tower": "Quincy", "max": 1, "isHero": True}) == ""
    assert btd6._odyssey_upgrade_caps(None) == ""
    # 由 path*NumBlockedTiers 计算三路开放层级：0/0/1 → 5-5-4
    assert btd6._odyssey_upgrade_caps({"path1NumBlockedTiers": 0, "path2NumBlockedTiers": 0,
                                       "path3NumBlockedTiers": 1}) == "5-5-4"
    # 全 0 → 5-5-5；异常值安全回退 5
    assert btd6._odyssey_upgrade_caps({"path1NumBlockedTiers": 2, "path2NumBlockedTiers": 3,
                                       "path3NumBlockedTiers": 4}) == "3-2-1"
    assert btd6._odyssey_upgrade_caps({"path1NumBlockedTiers": "x"}) == "5-5-5"


def test_odyssey_card_height():
    # 缺失 meta 回退 260（与 odyssey_diff_html 的空态高度一致）
    assert btd6._odyssey_card_height(None, 0) == 320
    meta = {"startingHealth": 150, "_availableTowers": [{"tower": "DartMonkey", "max": 1}],
            "_availablePowers": [{"power": "CashDrop", "max": 4}]}
    base = btd6._odyssey_card_height(meta, 1)
    # 地图越多卡片越高（每张 168px，估高余量由 trim 收尾）
    assert btd6._odyssey_card_height(meta, 3) == base + 2 * 168
    # 极限模式徽章：当前高度公式不再单独加成（渲染后有 trim 兜底）
    ext = dict(meta, isExtreme=True)
    assert btd6._odyssey_card_height(ext, 1) == base


def test_merge_history_merges_by_id(monkeypatch, tmp_path):
    monkeypatch.setattr(btd6.push, "HISTORY_FILE", str(tmp_path / "history.json"))
    # 首次合并写入并按 start 降序
    assert btd6._merge_history("boss", [{"id": "a", "start": 2}, {"id": "b", "start": 1}]) is True
    hist = btd6._load_history()
    assert [x["id"] for x in hist["boss"]] == ["a", "b"]
    # 重复 id 不视为变更
    assert btd6._merge_history("boss", [{"id": "a", "start": 2}]) is False
    # 新增更近期数排到最前
    assert btd6._merge_history("boss", [{"id": "c", "start": 9}]) is True
    hist = btd6._load_history()
    assert [x["id"] for x in hist["boss"]] == ["c", "a", "b"]
    # 空列表不写入
    assert btd6._merge_history("ct", []) is False
    assert "ct" not in btd6._load_history()


def test_odyssey_html_renders_difficulties():
    diffs = {
        "easy": {
            "meta": {"startingHealth": 150, "_rewards": ["MonkeyMoney:100"],
                     "_availablePowers": [{"power": "CashDrop", "max": 4}],
                     "_availableTowers": [{"tower": "DartMonkey", "max": 1}]},
            "maps": [{"name": "Odyssey Map 1", "img": "data:image/jpg;base64,M1",
                      "difficulty": "Easy", "startingCash": 650,
                      "leastCashUsed": 4000, "leastTiersUsed": 15}],
        },
        "medium": {"meta": None, "maps": []},
        "hard": {"meta": {"startingHealth": 100, "isExtreme": True, "_rewards": []},
                 "maps": []},
    }
    col = {"ev": dict(BOSS_UPCOMING, name="Sniper Target Practice",
                      description="打气球！"), "diffs": diffs}
    html = btd6.odyssey_diff_html(col, "easy", "简单")
    assert "Sniper Target Practice" in html and "打气球！" in html
    assert "简单" in html  # 难度标题渲染为「简单 / 标准」
    assert "猴币×100" not in html  # 奖励改为图标 + 数值
    assert "现金掉落" in html and "ody-power-tile" in html
    # IAP 紫色力量不在 availablePowers 也始终渲染（紫色座、无数量角标）
    assert "战斗猫" in html and "ody-power-iap" in html
    assert "Odyssey Map 1" in html and "M1" in html  # 地图缩略图
    assert "金钱限制" in html and "≤4,000" in html  # 岛屿金钱限制（leastCashUsed）
    assert "升级限制" in html and "≤15" in html  # 岛屿升级限制（leastTiersUsed）
    html_hard = btd6.odyssey_diff_html(col, "hard", "困难")
    assert "极限模式" in html_hard
    html_med = btd6.odyssey_diff_html(col, "medium", "中等")
    assert "（数据缺失）" in html_med


def test_player_html_renders_profile():
    p = {
        "displayName": "ISAB", "rank": 155, "veteranRank": 58, "achievements": 161,
        "mostExperiencedMonkey": "MonkeyVillage", "highestRound": 800, "followers": 5971,
        "bloonsPopped": {"bloonsPopped": 1884842684, "bossesPopped": 17154,
                         "goldenBloonsPopped": 500},
        "gameplay": {"gameCount": 100, "gamesWon": 90, "challengesCompleted": 821,
                     "cashEarned": 3197755568, "totalTrophiesEarned": 5,
                     "totalOdysseyStars": 7, "highestRoundCHIMPS": 500},
    }
    col = {"p": p, "banner": "data:image/png;base64,B", "avatar": "data:image/png;base64,A"}
    html = btd6.player_html(col)
    assert "ISAB" in html and "等级 155" in html and "老兵 58" in html
    assert "18.8亿" in html and "猴村" in html
    assert html.count("<img") == 2  # 横幅 + 头像


def test_player_text_fallback():
    p = {
        "displayName": "ISAB", "rank": 155, "veteranRank": 0, "achievements": 161,
        "mostExperiencedMonkey": "MonkeyVillage", "highestRound": 800, "followers": 5971,
        "bloonsPopped": {"bloonsPopped": 1884842684},
        "gameplay": {"highestRoundCHIMPS": 500},
    }
    text = btd6.player_text({"p": p})
    assert "ISAB" in text and "18.8亿" in text and "猴村" in text
    assert btd6.player_text({"empty": "未找到该玩家"}) == "未找到该玩家"


def test_odyssey_text_fallback():
    col = {"ev": dict(BOSS_UPCOMING, name="Skulls", description="骷髅主题"),
           "diffs": {"easy": {"meta": None, "maps": []},
                     "medium": {"meta": None, "maps": []},
                     "hard": {"meta": None, "maps": []}}}
    text = btd6.odyssey_text(col)
    assert "Skulls" in text and "骷髅主题" in text and "【简单】" in text
    assert btd6.odyssey_text({"empty": "🏰 当前没有远征活动"}) == "🏰 当前没有远征活动"


def test_ody_mode_icon_file():
    assert btd6._ody_mode_icon_file("Deflation") == "Deflation.png"
    assert btd6._ody_mode_icon_file("Impoppable") == "Impoppable.png"
    assert btd6._ody_mode_icon_file("CHIMPS") == "CHIMPS.png"
    assert btd6._ody_mode_icon_file("Clicks") == "CHIMPS.png"
    assert btd6._ody_mode_icon_file("HalfCash") == "HalfCash.png"
    assert btd6._ody_mode_icon_file("Half Cash") == "HalfCash.png"
    assert btd6._ody_mode_icon_file("AlternateBloonsRounds") == "AlternateBloonsRounds.png"
    assert btd6._ody_mode_icon_file("Standard") == "Standard.png"
    assert btd6._ody_mode_icon_file("") == ""


def test_ody_mode_icon_html_fallback():
    html = btd6._ody_mode_icon_html("NoSuchMode")
    assert "RaceIcon" in html or "🏁" in html or "ody-meta-ico" in html


def test_ody_mode_icon_standard_not_race(monkeypatch):
    """标准模式有专属图标 Standard.png；素材缺失时也不得回退成竞赛图标。"""
    monkeypatch.setattr(btd6.assets, "_mode_asset_data_url",
                        lambda f: "data:image/png;base64,xxx" if f == "Standard.png" else "")
    html = btd6._ody_mode_icon_html("Standard")
    assert "data:image/png;base64,xxx" in html
    monkeypatch.setattr(btd6.assets, "_mode_asset_data_url", lambda f: "")
    html2 = btd6._ody_mode_icon_html("Standard")
    assert "RaceIcon" not in html2 and "🏁" not in html2


def test_odyssey_hero_diff_marker():
    """英雄难度标注：三难度均可不标；中等起（中等+困难）红框；仅困难黑框。"""
    membership = {
        "Quincy": frozenset({"easy", "medium", "hard"}),
        "PatFusty": frozenset({"medium", "hard"}),
        "Ezili": frozenset({"hard"}),
    }
    assert btd6._odyssey_hero_marker(membership, "Quincy") == ""
    assert btd6._odyssey_hero_marker(membership, "PatFusty") == " is-medium"
    assert btd6._odyssey_hero_marker(membership, "Ezili") == " is-hard"
    # 未知英雄 / 怪异组合不标
    assert btd6._odyssey_hero_marker(membership, "Sauda") == ""
    assert btd6._odyssey_hero_marker({"X": frozenset({"easy", "hard"})}, "X") == ""


def test_odyssey_available_html_hero_markers():
    """合卡英雄面板按难度出框：Quincy 无框 / PatFusty 红框 / Ezili 黑框。"""
    def towers(names):
        return [{"tower": n, "isHero": True, "max": 1} for n in names]
    diffs = {
        "easy": {"meta": {"_availableTowers": towers(["Quincy"])}},
        "medium": {"meta": {"_availableTowers": towers(["Quincy", "PatFusty"])}},
        "hard": {"meta": {"_availableTowers": towers(["Quincy", "PatFusty", "Ezili"])}},
    }
    html = btd6._odyssey_available_html(diffs["hard"]["meta"], diffs)
    assert html.count("is-medium") == 1  # PatFusty：中等起可用
    assert html.count("is-hard") == 1    # Ezili：仅困难可用
    quincy_card = f"ody-unit-card hero cat-hero available' title='{btd6.assets._tower_display_name('Quincy', True)}'"
    assert quincy_card in html          # 三难度均可用：无难度框


def test_mode_cn_translates_odyssey_modes():
    # 图四/图五等：Deflation / Impoppable 此前漏译
    assert btd6.mode_cn("Deflation") == "放气"
    assert btd6.mode_cn("Impoppable") == "不可击破"
    assert btd6.mode_cn("DoubleMoabHealth") == "双倍生命MOAB"
    assert btd6.mode_cn("AlternateBloonsRounds") == "替代气球回合"
    # 带空格 / CamelCase 两种 API 写法都要命中
    assert btd6.mode_cn("Half Cash") == "金币减半"
    assert btd6.mode_cn("HalfCash") == "金币减半"
    assert btd6.mode_cn("Double HP") == "双倍血量"
    assert btd6.mode_cn("DoubleHP") == "双倍血量"
    assert btd6.mode_cn("UnknownMode") == "UnknownMode"


def test_odyssey_map_row_shows_chinese_mode():
    diffs = {
        "easy": {"meta": {"startingHealth": 150}, "maps": [
            {"name": "Odyssey Map 4", "map": "Balance", "img": "",
             "difficulty": "Hard", "mode": "Deflation",
             "startingCash": 30000, "startRound": 50, "endRound": 80},
            {"name": "Odyssey Map 5", "map": "Ascent", "img": "",
             "difficulty": "Hard", "mode": "Impoppable",
             "startingCash": 10000, "startRound": 25, "endRound": 100},
        ]},
        "medium": {"meta": None, "maps": []},
        "hard": {"meta": None, "maps": []},
    }
    col = {"ev": dict(BOSS_UPCOMING, name="ModeCN", description=""), "diffs": diffs}
    html = btd6.odyssey_diff_html(col, "easy", "简单")
    assert "放气" in html and "Deflation" not in html
    assert "不可击破" in html and "Impoppable" not in html


def test_odyssey_trophy_defaults_match_bwiki():
    # BWIKI《征程》：简单15 / 中等25 / 困难50
    assert btd6._ODYSSEY_TROPHY_DEFAULT == {"easy": 15, "medium": 25, "hard": 50}
    assert btd6._ODYSSEY_TROPHY == {}


def test_odyssey_unit_ring_class_by_difficulty():
    diffs = {
        "easy": {"meta": {"_availableTowers": [
            {"tower": "DanDMonke", "isHero": True, "max": 1},
            {"tower": "Adora", "isHero": True, "max": 1},
        ]}},
        "medium": {"meta": {"_availableTowers": [
            {"tower": "DanDMonke", "isHero": True, "max": 1},
            {"tower": "Adora", "isHero": True, "max": 1},
        ]}},
        "hard": {"meta": {"_availableTowers": [
            {"tower": "DanDMonke", "isHero": True, "max": 1},
        ]}},
    }
    m = btd6._odyssey_unit_membership(diffs)
    assert m["DanDMonke"] == frozenset({"easy", "medium", "hard"})
    assert m["Adora"] == frozenset({"easy", "medium"})
    # 与地图色环同色：全难度三环，简单+中等两环（无黑=困难不可用）
    assert btd6._odyssey_unit_ring_class("DanDMonke", m) == "ody-diff-emh"
    assert btd6._odyssey_unit_ring_class("Adora", m) == "ody-diff-em"


def test_odyssey_island_limits():
    assert btd6._odyssey_island_limits({}) == []
    assert btd6._odyssey_island_limits({"leastCashUsed": -1, "leastTiersUsed": -1}) == []
    assert btd6._odyssey_island_limits({"leastCashUsed": 4000}) == [
        ("金钱限制", "≤4,000", "least_cash")]
    assert btd6._odyssey_island_limits({"leastTiersUsed": 15}) == [
        ("升级限制", "≤15", "least_tiers")]
    assert btd6._odyssey_island_limits({"leastCashUsed": 7500, "leastTiersUsed": 10}) == [
        ("金钱限制", "≤7,500", "least_cash"),
        ("升级限制", "≤10", "least_tiers"),
    ]
    assert btd6._odyssey_island_limits({"leastCashUsed": "x", "leastTiersUsed": None}) == []


def test_odyssey_text_includes_island_limits():
    col = {"ev": dict(BOSS_UPCOMING, name="Not all Heroes", description=""),
           "diffs": {
               "easy": {"meta": None, "maps": [
                   {"name": "Odyssey Map 1", "leastCashUsed": 4000, "leastTiersUsed": -1},
                   {"name": "Odyssey Map 2", "leastCashUsed": -1, "leastTiersUsed": 15},
               ]},
               "medium": {"meta": None, "maps": []},
               "hard": {"meta": None, "maps": []},
           }}
    text = btd6.odyssey_text(col)
    assert "Odyssey Map 1（金钱限制≤4,000）" in text
    assert "Odyssey Map 2（升级限制≤15）" in text


# ---------------- 渲染缓存 / 素材缓存 / 预热 ----------------

def test_render_card_sync_reuses_cached_png(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(btd6.assets, "CACHE_DIR", str(tmp_path))

    def fake_render(html, prefix, cache_dir, max_age, dpi):
        calls.append(html[:10])
        p = os.path.join(cache_dir, f"raw_{len(calls)}.png")
        with open(p, "wb") as f:
            f.write(b"x")
        return p

    monkeypatch.setattr(btd6.cards, "render_html_to_png", fake_render)
    html = "<html>aaa</html>"
    p1 = btd6._render_card_sync("t", html)
    p2 = btd6._render_card_sync("t", html)  # 同内容命中缓存，不再渲染
    assert p1 == p2 and len(calls) == 1
    p3 = btd6._render_card_sync("t", "<html>bbb</html>")
    assert p3 != p1 and len(calls) == 2


def test_render_card_sync_persists_stable_cards(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(btd6.assets, "CACHE_DIR", str(tmp_path))

    def fake_render(html, prefix, cache_dir, max_age, dpi):
        calls.append((html, cache_dir))
        p = os.path.join(cache_dir, f"raw_{len(calls)}.png")
        os.makedirs(cache_dir, exist_ok=True)
        with open(p, "wb") as f:
            f.write(b"x")
        return p

    monkeypatch.setattr(btd6.cards, "render_html_to_png", fake_render)
    p1 = btd6._render_card_sync("btd6rule", "<html>same</html>")
    p2 = btd6._render_card_sync("btd6rule", "<html>same</html>")
    assert p1 == p2 and len(calls) == 1
    assert os.path.dirname(p1) == os.path.join(str(tmp_path), "cards")
    assert os.path.dirname(calls[0][1]) == str(tmp_path)

    p3 = btd6._render_card_sync("btd6rule", "<html>changed</html>")
    assert p3 != p1 and len(calls) == 2
    assert os.path.exists(p1) and os.path.exists(p3)


def test_asset_data_url_caches_to_disk(monkeypatch, tmp_path):
    monkeypatch.setattr(btd6.assets, "ASSET_DIR", str(tmp_path))

    class _Resp:
        content = b"\x89PNG\r\n\x1a\ndata"
        headers = {"content-type": "image/png"}

        def raise_for_status(self):
            return None

    class _Client:
        async def get(self, url, **kw):
            return _Resp()

    monkeypatch.setattr(btd6.nkapi, "get_http_client", lambda t, proxy=None: _Client())
    url = "https://static-api.nkstatic.com/img.png"
    d1 = asyncio.run(btd6._asset_data_url(url))
    assert d1.startswith("data:image/png;base64,")
    btd6._asset_mem.clear()  # 清掉内存层，验证落盘缓存仍可命中
    d2 = asyncio.run(btd6._asset_data_url(url))
    assert d1 == d2
    # 第二次应命中磁盘缓存：换成会抛异常的客户端验证不再发请求
    def boom(t, proxy=None):
        raise AssertionError("disk cache hit expected")

    monkeypatch.setattr(btd6.nkapi, "get_http_client", boom)
    assert asyncio.run(btd6._asset_data_url(url)) == d1


def test_asset_data_url_empty_url():
    assert asyncio.run(btd6._asset_data_url("")) == ""


def test_asset_data_url_rejects_unverified_image_bytes(monkeypatch):
    class _Resp:
        content = b"not an image"
        headers = {"content-type": "image/svg+xml"}

        def raise_for_status(self):
            return None

    class _Client:
        async def get(self, url, **kw):
            return _Resp()

    monkeypatch.setattr(btd6.nkapi, "get_http_client", lambda t, proxy=None: _Client())
    assert asyncio.run(btd6._asset_data_url("https://static-api.nkstatic.com/not-image.svg")) == ""


def test_prune_cache_files_obeys_count_and_bytes(tmp_path):
    paths = [tmp_path / f"{i}.txt" for i in range(3)]
    for i, path in enumerate(paths):
        path.write_bytes(b"x" * 10)
        os.utime(path, (i + 1, i + 1))
    btd6._prune_cache_files(str(tmp_path), ".txt", max_files=2, max_bytes=100)
    assert not paths[0].exists()
    assert paths[1].exists() and paths[2].exists()


def test_overview_html_embeds_images():
    """总览卡片图标全部来自本地 UI 素材/占位符，collect 层不再预取远端配图字段。"""
    data = {
        "races": [RACE_ACTIVE], "bosses": [BOSS_UPCOMING], "cts": [CT_ACTIVE], "now": NOW,
    }
    html = btd6.overview_html(data)
    # 三段式结构：进行中/即将开始/已结束 段落齐备
    assert "进行中" in html and "即将开始" in html and "已结束" in html
    # 三行活动行（race 进行中 / boss 未开始 / ct 进行中），每行含图标+名称+日期+状态
    assert html.count("<div class='ev-row'>") == 3
    # 已删除的预取字段不再参与渲染（图标为本地 data URL 或 emoji 占位）
    assert "race_map_by_id" not in html and "boss_img_by_id" not in html


def test_rules_html_embeds_map_image():
    html = btd6.rules_html({
        "prefix": "🏁 竞赛", "meta": META, "map_img": "data:image/png;base64,MAP",
        "side_img": "", "scoring_cn": "最快用时",
    })
    assert "<img" in html and "MAP" in html


def test_prewarm_once_renders_active_leaderboards_only(monkeypatch):
    """瘦身后预热：仅归档 + 进行中竞赛/Boss 榜单；不再渲染总览/规则/每日卡。"""
    rendered = []

    async def fake_render(prefix, html_fn):
        rendered.append(prefix)
        return "/tmp/x.png"

    data = {
        "races": [RACE_ACTIVE], "bosses": [BOSS_UPCOMING], "cts": [CT_ACTIVE], "now": NOW,
    }

    async def fake_collect():
        return data

    lb = {"head": "h", "status": "s", "entries": [(1, "a", "1:00.000")]}

    async def fake_lb(kind, variant, rows):
        return lb

    async def fake_archive(data=None):
        return None

    async def fake_collect_ct(now=None):
        return {"ev": CT_ACTIVE, "number": 1, "nk_tiles": [], "ct_tiles": {},
                "daily_powers": [], "event_relics": [], "now": NOW}

    monkeypatch.setattr(btd6.cards, "_render_card", fake_render)
    monkeypatch.setattr(btd6.collect, "collect_overview", fake_collect)
    monkeypatch.setattr(btd6.collect, "collect_leaderboard", fake_lb)
    monkeypatch.setattr(btd6.collect, "collect_ct", fake_collect_ct)
    monkeypatch.setattr(btd6.push, "_archive_events", fake_archive)

    asyncio.run(btd6._prewarm_once())
    # 竞赛榜 + Boss 标准榜 + CT 个人榜 + CT 地图卡（总览 + 5 张显示预设图），无 btd6ov/btd6rule/每日
    assert rendered == ["btd6lb", "btd6lb", "btd6lb", "btd6ctd",
                        "btd6ctp_default", "btd6ctp_gametypes", "btd6ctp_maps", "btd6ctp_heroes",
                        "btd6ctp_coords"]
    assert btd6.push._prewarm_running is False

    # 并发保护：预热进行中再次触发直接返回
    rendered.clear()
    btd6.push._prewarm_running = True
    asyncio.run(btd6._prewarm_once())
    assert rendered == []
    btd6.push._prewarm_running = False


# ---------------- 2026-08-30 审查修复补充 ----------------

def test_fetch_leaderboard_paginated_no_duplicate_request(monkeypatch):
    """分页拉取：next 随信封缓存，同一 URL 不再"fetch_body 后又 _http_get"重复请求；
    TTL 内重复查询全部走缓存（含 next），不发起任何请求。"""
    http_calls = []

    def _mk(entries, nxt=None):
        class _Resp:
            content = b"{}"

            def raise_for_status(self):
                return None

            def json(self):
                return {"success": True, "body": entries, "next": nxt}

        return _Resp()

    envelopes = {
        "https://data.ninjakiwi.com/lb": _mk(
            [{"displayName": f"p1_{i}", "score": i} for i in range(50)],
            "https://data.ninjakiwi.com/lb?page=2"),
        "https://data.ninjakiwi.com/lb?page=2": _mk(
            [{"displayName": f"p2_{i}", "score": i} for i in range(5)]),
    }

    async def fake_http_get(url, timeout):
        http_calls.append(url)
        return envelopes[url]

    monkeypatch.setattr(btd6.nkapi, "_http_get", fake_http_get)
    entries = asyncio.run(btd6.fetch_leaderboard_paginated("https://data.ninjakiwi.com/lb", 60))
    assert len(entries) == 55
    assert [e["displayName"] for e in entries[50:]] == [f"p2_{i}" for i in range(5)]
    # 每个 URL 恰好一次信封请求（旧逻辑在第 1 页会请求两次）
    assert http_calls == ["https://data.ninjakiwi.com/lb", "https://data.ninjakiwi.com/lb?page=2"]
    assert btd6._cache_get("https://data.ninjakiwi.com/lb") is not None
    # 第二次查询：缓存（body + next）全命中，零请求
    entries2 = asyncio.run(btd6.fetch_leaderboard_paginated("https://data.ninjakiwi.com/lb", 60))
    assert len(entries2) == 55
    assert http_calls == ["https://data.ninjakiwi.com/lb", "https://data.ninjakiwi.com/lb?page=2"]


def test_fetch_leaderboard_paginated_next_unknown_falls_back(monkeypatch):
    """body 命中缓存但 next 未知（旧缓存条目）时，补一次信封请求读 next。"""
    http_calls = []

    class _Resp:
        content = b"{}"

        def raise_for_status(self):
            return None

        def json(self):
            return {"success": True, "body": [], "next": None}

    async def fake_http_get(url, timeout):
        http_calls.append(url)
        return _Resp()

    monkeypatch.setattr(btd6.nkapi, "_http_get", fake_http_get)
    btd6._cache_put("https://data.ninjakiwi.com/lb", [{"displayName": "a", "score": 1}])
    entries = asyncio.run(btd6.fetch_leaderboard_paginated("https://data.ninjakiwi.com/lb", 50))
    assert [e["displayName"] for e in entries] == ["a"]
    assert http_calls == ["https://data.ninjakiwi.com/lb"]
    assert "https://data.ninjakiwi.com/lb" in btd6._lb_next_cache


def test_fetch_rank_entry_direct_target_page(monkeypatch):
    """排名查询直接拉目标页，不从第 1 页逐页串行拉 20 页。"""
    calls = []
    entries_p1 = [{"displayName": f"p1_{i}", "score": 100000 + i} for i in range(50)]
    entries_p2 = [{"displayName": f"p2_{i}", "score": 200000 + i} for i in range(50)]
    bodies = {
        btd6.URL_RACES: [RACE_ACTIVE],
        RACE_ACTIVE["leaderboard"]: entries_p1,
        RACE_ACTIVE["leaderboard"] + "?page=2": entries_p2,
    }

    async def fake_fetch(url):
        calls.append(url)
        return bodies.get(url, [])

    monkeypatch.setattr(btd6.nkapi, "fetch_body", fake_fetch)
    # 第 2 页名次：仅拉活动列表 + 目标页各一次，不从第 1 页逐页串行拉
    entry = asyncio.run(btd6.fetch_rank_entry("race", "", 60))
    assert entry["displayName"] == "p2_9"
    assert calls == [btd6.URL_RACES, RACE_ACTIVE["leaderboard"] + "?page=2"]
    # 第 1 页常见场景行为不变
    calls.clear()
    entry = asyncio.run(btd6.fetch_rank_entry("race", "", 2))
    assert entry["displayName"] == "p1_1"
    assert calls == [btd6.URL_RACES, RACE_ACTIVE["leaderboard"]]
    # 榜单不足该名次 → None（由调用方报"未找到/超出可查范围"），且只请求了目标页
    calls.clear()
    assert asyncio.run(btd6.fetch_rank_entry("race", "", 500)) is None
    assert calls == [btd6.URL_RACES, RACE_ACTIVE["leaderboard"] + "?page=10"]


def test_fetch_rank_entry_beyond_max_page_returns_none(monkeypatch):
    """boss/ct 每页 25 人，排名 501-1000 超出 LB_MAX_PAGE=20 → 直接 None，不发任何请求。"""
    calls = []

    async def fake_fetch(url):
        calls.append(url)
        return []

    monkeypatch.setattr(btd6.nkapi, "fetch_body", fake_fetch)
    assert asyncio.run(btd6.fetch_rank_entry("boss", "standard", 600)) is None
    assert calls == []


def test_push_jobs_apscheduler_compat():
    """push.py 的全部 scheduled_job 装饰器参数必须与真实 APScheduler 兼容。

    APScheduler 3.11 的 scheduled_job 装饰器内部恒以 replace_existing=True 注册，
    显式传 replace_existing 会与内部关键字冲突（add_job() got multiple values），
    导致插件导入失败；conftest 的 scheduler stub 接受任意参数无法拦截，
    此处对真实签名做校验。
    """
    import re as _re
    import subprocess
    import sys as _sys
    from pathlib import Path as _Path

    # conftest 会 stub 掉 apscheduler，因此用干净的子进程取真实签名
    code = ("import inspect; from apscheduler.schedulers.asyncio import AsyncIOScheduler; "
            "print(','.join(inspect.signature(AsyncIOScheduler.scheduled_job).parameters))")
    proc = subprocess.run([_sys.executable, "-c", code], capture_output=True, text=True)
    assert proc.returncode == 0, f"无法获取 APScheduler 真实签名: {proc.stderr}"
    real_params = set(proc.stdout.strip().split(","))
    real_params |= {"hour", "minute", "second", "day", "week", "day_of_week",
                    "month", "year", "start_date", "end_date", "timezone", "jitter"}
    src = _Path(btd6.push.__file__).read_text(encoding="utf-8")
    src_nc = _re.sub(r"#.*", "", src)  # 去掉注释，避免误拦说明文字
    calls = _re.findall(r"@scheduler\.scheduled_job\((.*?)\)\n(?:async )?def",
                        src_nc, flags=_re.DOTALL)
    # 幂等注册用 scheduler.add_job(..., replace_existing=True) 是官方推荐写法，允许存在；
    # 仅 @scheduler.scheduled_job 装饰器参数不得含 replace_existing（3.11 内部恒为 True，
    # 显式传入会 add_job() got multiple values 导致插件导入失败）。
    assert not any("replace_existing" in c for c in calls), (
        "scheduled_job 装饰器不接受 replace_existing，需幂等注册请用 scheduler.add_job(...)")
    assert len(calls) >= 20, "未能从 push.py 解析出全部定时任务装饰器"
    for call in calls:
        kwargs = set(_re.findall(r"(\w+)\s*=", call)) - {"cron"}
        unknown = kwargs - real_params
        assert not unknown, f"scheduled_job 存在真实 APScheduler 不接受的参数: {unknown}"


def test_fetch_body_no_scores_available_is_empty_state(monkeypatch):
    """NK API 对暂无分数的榜单返回 success=false + "No Scores Available"，
    属空态而非故障：应返回空列表并写缓存（next=None 终止分页），不抛异常。"""
    _URL = "https://data.ninjakiwi.com/btd6/ct/testev/leaderboard/player"

    class _Resp:
        content = b'{"error": "No Scores Available", "success": false}'

        def raise_for_status(self):
            pass

        def json(self):
            return {"error": "No Scores Available", "success": False}

    async def fake_get(url, timeout):
        return _Resp()

    monkeypatch.setattr(btd6.nkapi, "_http_get", fake_get)
    body = asyncio.run(btd6.fetch_body(_URL))
    assert body == []
    assert _URL in btd6.nkapi._cache
    assert btd6.nkapi._lb_next_cache[_URL] is None
    # 缓存命中后重复取同样为空态，不再发请求
    assert asyncio.run(btd6.fetch_body(_URL)) == []


def test_push_daily_uses_real_prefix(monkeypatch, tmp_path):
    """每日推送：高级/标准各用真实期号前缀，不复用外层 Standard 的 label。"""
    monkeypatch.setattr(btd6.push, "BTD6_PUSH_STATE_FILE", str(tmp_path / "state.json"))
    sent = []

    class _Bot:
        async def send_group_msg(self, group_id=None, message=None, **kw):
            sent.append(str(message))

    async def fake_render(prefix, html_fn):
        # 必须是绝对路径：Windows 下 Path("/tmp/x.png") 非绝对，as_uri() 会抛 ValueError
        return str(tmp_path / "x.png")

    async def fake_collect_dual():
        return {"prefix": "每日挑战", "announce": "标准·第2936期 / 高级·第2923期",
                "meta": {}, "variants": [], "ev": {}, "map_img": "", "side_img": ""}

    monkeypatch.setattr(btd6.push, "get_bot", lambda: _Bot())
    monkeypatch.setattr(btd6.cards, "_render_card", fake_render)
    monkeypatch.setattr(btd6.collect, "collect_daily_dual", fake_collect_dual)

    asyncio.run(btd6._btd6_push_single(
        "daily", {"id": "d1", "name": "Standard 2936: X"}, "d1", "Standard 2936: X", {100}))
    # 标准+高级合并为一张卡：一条详情、文案带双期号
    assert len(sent) == 1
    assert "每日挑战已刷新·标准·第2936期 / 高级·第2923期" in sent[0]


def test_push_single_coop_sends_card(monkeypatch, tmp_path):
    """Co-op 挑战推送：单卡推送，名称取 metadata.name；成功后独立标记 coop。"""
    monkeypatch.setattr(btd6.push, "BTD6_PUSH_STATE_FILE", str(tmp_path / "state.json"))
    sent = []

    class _Bot:
        async def send_group_msg(self, group_id=None, message=None, **kw):
            sent.append(str(message))

    async def fake_render(prefix, html_fn):
        # 必须是绝对路径：Windows 下 Path("/tmp/x.png") 非绝对，as_uri() 会抛 ValueError
        return str(tmp_path / "coop.png")

    async def fake_coop():
        return {"prefix": "Co-op 挑战", "meta": {"name": "GreatMonkey765's Challenge"},
                "map_img": "", "side_img": "", "scoring_cn": "固定种子",
                "kind_label": "Co-op 挑战", "stale_note": ""}

    monkeypatch.setattr(btd6.push, "get_bot", lambda: _Bot())
    monkeypatch.setattr(btd6.cards, "_render_card", fake_render)
    monkeypatch.setattr(btd6.collect, "collect_daily_coop", fake_coop)

    asyncio.run(btd6._btd6_push_single(
        "coop", {"id": "coopmt2nxyem", "name": "coop - GreatMonkey765's Challenge"},
        "coopmt2nxyem", "coop - GreatMonkey765's Challenge", {100}))
    assert any("Co-op 挑战已刷新：GreatMonkey765's Challenge" in m for m in sent)
    assert btd6.push._last_pushed().get("coop") == "coopmt2nxyem"  # 独立 coop 推送标记


def test_push_coop_kind_picks_latest_created(monkeypatch, tmp_path):
    """coop 采样：跳过未来排期条目（元数据未开放），取 createdAt ≤ 当前 的最新一期；已推送则跳过。"""
    monkeypatch.setattr(btd6.push, "BTD6_PUSH_STATE_FILE", str(tmp_path / "state.json"))
    seen = {}

    async def fake_enqueue(kind, ev, ev_id, label):
        seen["kind"], seen["ev_id"] = kind, ev_id

    monkeypatch.setattr(btd6.push, "_enqueue_push", fake_enqueue)
    monkeypatch.setattr(btd6.push, "_push_groups", lambda: {100})
    monkeypatch.setattr(btd6.push, "get_bot", lambda: object())
    now_ms = int(time.time() * 1000)
    items = [
        {"name": "Standard 9999: X", "id": "std1", "createdAt": now_ms - DAY},
        {"name": "coop - Old", "id": "coopold", "createdAt": now_ms - 3 * DAY},
        {"name": "coop - Current", "id": "coopcur", "createdAt": now_ms - DAY},
        {"name": "coop - Future", "id": "coopfuture", "createdAt": now_ms + DAY},
    ]

    async def fake_fetch(url):
        return items

    monkeypatch.setattr(btd6.nkapi, "fetch_body", fake_fetch)
    asyncio.run(btd6.push._btd6_push_kind("coop"))
    assert seen == {"kind": "coop", "ev_id": "coopcur"}

    # 已推送过同一期：不再重发
    monkeypatch.setattr(btd6.push, "_last_pushed", lambda: {"coop": "coopcur"})
    seen.clear()
    asyncio.run(btd6.push._btd6_push_kind("coop"))
    assert seen == {}


def test_collect_daily_coop(monkeypatch):
    """coop 采集：prefix=Co-op 挑战（不带「每日」）+ kind_label；未来排期不参与选期。"""
    meta = dict(META, name="GreatMonkey765's Challenge")
    now_ms = int(time.time() * 1000)
    bodies = {
        btd6.URL_DAILY: [
            {"name": "Standard 2944: X", "id": "rot1", "createdAt": now_ms - DAY,
             "metadata": "https://meta/std"},
            {"name": "coop - Old", "id": "coopold", "createdAt": now_ms - 3 * DAY,
             "metadata": "https://meta/old"},
            {"name": "coop - Current", "id": "coopcur", "createdAt": now_ms - DAY,
             "metadata": "https://meta/cur"},
            {"name": "coop - Future", "id": "coopfuture", "createdAt": now_ms + DAY,
             "metadata": "https://meta/future"},
        ],
        "https://meta/cur": meta,
    }
    monkeypatch.setattr(btd6.nkapi, "fetch_body", _fake_fetch_factory(bodies))
    # 选期纯函数：只认 name 以 coop 开头且 createdAt ≤ now 的条目，取最新一期
    items = bodies[btd6.URL_DAILY]
    assert btd6._coop_pick(items, now_ms)["id"] == "coopcur"
    assert btd6._coop_pick(items, now_ms - 2 * DAY)["id"] == "coopold"
    assert btd6._coop_pick([x for x in items if x["id"] == "coopfuture"], now_ms) is None
    col = asyncio.run(btd6.collect_daily_coop())
    assert col.get("prefix") == "Co-op 挑战" and col.get("kind_label") == "Co-op 挑战"
    assert "每日" not in col.get("prefix", "")
    assert col["meta"]["name"] == "GreatMonkey765's Challenge"
    assert col.get("stale_note") == ""
    # 空列表 → 空态文案
    monkeypatch.setattr(btd6.nkapi, "fetch_body", _fake_fetch_factory({btd6.URL_DAILY: []}))
    assert asyncio.run(btd6.collect_daily_coop()) == {"empty": "暂无 Co-op 挑战数据"}


def test_rules_html_coop_card():
    """Co-op 卡：大标题=中文地图名，类型/作者在副标题，日历徽章。"""
    col = {"prefix": "Co-op 挑战", "meta": dict(META, name="GreatMonkey765's Challenge"),
           "map_img": "", "side_img": "",
           "scoring_cn": "固定种子", "kind_label": "Co-op 挑战", "stale_note": ""}
    html = btd6.rules_html(col)
    # META.map 若有映射则用中文地图名；否则回退「协作挑战」
    map_title = btd6.i18n.map_cn(str(META.get("map") or "")) or "协作挑战"
    assert map_title in html or "协作挑战" in html
    assert "每日Coop" not in html
    assert "Co-op 挑战" in html
    assert "GreatMonkey765" in html  # 作者名在副标题
    assert "race-emblem-img" in html  # 每日系日历徽章


def test_rules_html_daily_title_cn():
    """每日卡大标题=中文地图名；作者名与期号在副标题。"""
    col = {"prefix": "每日标准·第2956期",
           "meta": dict(META, name="ValiantBadger2's Challenge", map="TreeStump"),
           "map_img": "", "side_img": "", "scoring_cn": "固定种子", "stale_note": ""}
    html = btd6.rules_html(col)
    assert "树桩" in html
    assert "ValiantBadger2" in html
    assert "每日标准·第2956期" in html
    col_adv = {"prefix": "每日高级·第2943期",
               "meta": dict(META, name="Leonard's Challenge", map="TreeStump"),
               "map_img": "", "side_img": "", "scoring_cn": "固定种子", "stale_note": ""}
    html_adv = btd6.rules_html(col_adv)
    assert "树桩" in html_adv
    assert "Leonard" in html_adv


def test_cooldown_release_and_ct_key():
    event = _ev(".btd6领土")
    # ct 命令使用独立冷却 key，不再与 events 共用
    assert btd6._cooldown_remaining(event, "ct", "default") == 0
    assert btd6._cooldown_remaining(event, "events", "default") == 0
    assert btd6._cooldown_remaining(event, "ct", "default") >= 1
    # 失败路径回滚后可立即重试
    btd6._release_cooldown(event, "ct")
    assert btd6._cooldown_remaining(event, "ct", "default") == 0


def test_translation_tables_unified():
    """两套中文翻译表已合并：驼峰与带空格键归一化命中，译名以总览主路径为准。"""
    assert btd6.tower_cn("MonkeyVillage") == "猴村" == btd6.tower_cn("Monkey Village")
    assert btd6.tower_cn("DartMonkey") == "飞镖猴" == btd6.tower_cn("Dart Monkey")
    assert btd6.tower_cn("Skywarden") == "天穹守望者"  # v56 官方简体中文名
    assert btd6.tower_cn("GlueGunner") == "胶水枪手" == btd6.tower_cn("Glue Gunner")
    assert btd6.hero_cn("StrikerJones") == "琼斯"
    assert btd6.hero_cn("DanDMonke") == "丹迪猴"
    assert btd6.hero_cn("Captain Churchill") == "丘吉尔"
    assert btd6.boss_cn("Phayze") == "菲茨" == btd6.boss_cn("phayze")
    assert btd6.boss_cn("Blastapopolous") == "轰炸飞艇"  # API 历史拼写变体
    # 旧 rush 侧重复表已删除
    for gone in ("_BOSS_CN", "_TOWER_CN", "_HERO_CN"):
        assert not hasattr(btd6, gone)


def test_rush_card_has_data_version_footer():
    """rush 卡片底部带数据版本小字。"""
    col = {"ev": {"id": "rush1", "name": "A Boss Rush Event", "start": NOW - DAY, "end": NOW + DAY},
           "hero": "",
           "diffs": {"default": {"meta": {"isExtreme": False}, "maps": [
               {"stage": 1, "name": "Island 1", "map": "Bloonarius", "map_name": "Logs",
                "map_img": "", "boss": "Bloonarius", "kills": 100,
                "rewards": [("猴币", "100")], "reward_text": "猴币 100",
                "towers": ["DartMonkey"], "removed": [], "relics": [], "new_relic": None,
                "img": "data:image/png;base64,BOSS"},
           ]}}}
    html = btd6._rush_diff_html(col)
    assert "数据版本: Constants v3.0.0 · rushgen" in html
    assert "布隆纳留斯" in html  # 合并后的统一 Boss 译名（总览主路径）


# ---------------- 2026-08-30 复查修复回归 ----------------

def test_text_stale_note_appended_without_crash():
    """A1 回归：带 stale_note 的采集结果在三个文本出口不再抛 TypeError。"""
    note = "（数据已 24+ 小时未刷新，可能过期）"
    lb_col = {"head": "🏁 竞赛「T」排行榜", "status": "剩余 1小时",
              "entries": [(1, "a", "1:00.000")], "stale_note": note}
    text = btd6.leaderboard_text(lb_col)
    assert note in text and text.endswith(note)
    p = {"displayName": "ISAB", "rank": 1, "bloonsPopped": {}, "gameplay": {}}
    assert note in btd6.player_text({"p": p, "stale_note": note})


def test_all_exports_resolvable():
    """B4 回归：__all__ 里的每个名字都必须真实存在于模块命名空间（防幽灵导出再犯）。"""
    assert set(btd6.__all__) <= set(dir(btd6))


def test_cache_budget_recovers_after_stale_hit_and_rewrite(monkeypatch):
    """B2 回归：条目 TTL 过期 + stale 命中 + 后台刷新写入新数据后，字节预算能回落。"""
    monkeypatch.setattr(btd6.nkapi, "MAX_JSON_MEM_BYTES", 10 ** 9)
    url = btd6.URL_RACES
    btd6._cache_put(url, {"old": "a" * 500})
    # 模拟 TTL 过期后 _cache_get 弹出
    _expiry, body = btd6._cache[url]
    btd6._cache[url] = (time.monotonic() - 1, body)
    assert btd6._cache_get(url) is None
    # 过期弹出同步清 _cache_sizes（死账不复存在），_stale 及伴随字典保留维持 SWR
    assert url not in btd6._cache_sizes
    assert url in btd6._stale and url in btd6._stale_at

    async def fake_refresh(u):
        btd6._cache_put(u, {"new": "b" * 500})

    monkeypatch.setattr(btd6.nkapi, "_refresh_url", fake_refresh)

    async def main():
        served = await btd6.fetch_body(url)  # stale 命中
        await asyncio.sleep(0.01)  # 等后台刷新任务写入新条目
        return served

    assert asyncio.run(main()) == {"old": "a" * 500}
    total = sum(btd6._cache_sizes.get(u, 0) for u in btd6._cache)
    assert total > 0 and total == btd6._cache_sizes[url]  # 预算只含新条目


def test_cache_eviction_cleans_side_dictionaries(monkeypatch):
    """B2 回归：预算淘汰 victim 时旁路字典（stale/next/stale_served/fail_counts）同步清理。"""
    url = "https://data.ninjakiwi.com/evict-old"
    url2 = "https://data.ninjakiwi.com/evict-new"
    size = btd6._body_size({"pad": "a" * 100})
    monkeypatch.setattr(btd6.nkapi, "MAX_JSON_MEM_BYTES", size + 10)
    btd6._cache_put(url, {"pad": "a" * 100})
    btd6._lb_next_cache[url] = url + "?page=2"
    btd6._stale_served.add(url)
    btd6._refresh_fail_counts[url] = 2
    btd6._cache_put(url2, {"pad": "b" * 100})  # 触发预算淘汰：最旧的 url 整体移除
    assert url not in btd6._cache and url not in btd6._stale
    assert url not in btd6._cache_sizes and url not in btd6._stale_at
    assert url not in btd6._lb_next_cache
    assert url not in btd6._stale_served
    assert url not in btd6._refresh_fail_counts
    assert url2 in btd6._cache  # 新条目仍在预算内


def test_handler_rules_boss_failure_releases_cooldown(monkeypatch):
    """C1：Boss 规则双版本全部失败时回滚冷却，允许立即重试。"""
    event = _ev(".btd6boss")

    async def broken(url):
        raise RuntimeError("down")

    monkeypatch.setattr(btd6.nkapi, "fetch_body", broken)
    with pytest.raises(FinishedException):
        asyncio.run(btd6.boss_cmd.handlers[0](event))
    # 处理器入口先加冷却、失败路径必须回滚：结束消息为失败文案而非限频文案
    assert "获取 BTD6 规则失败" in str(btd6.boss_cmd.finished[-1])
    assert not any(k.endswith(":rules") for k in btd6._cooldowns)


def test_handler_leaderboard_double_board_failure_releases_cooldown(monkeypatch):
    """C1：默认双榜全部失败时回滚冷却，允许立即重试。"""
    event = _ev(".btd6排行 boss")

    async def broken(url):
        raise RuntimeError("down")

    monkeypatch.setattr(btd6.nkapi, "fetch_body", broken)
    with pytest.raises(FinishedException):
        asyncio.run(btd6.lb_cmd.handlers[0](event))
    assert "获取 BTD6 排行榜失败" in str(btd6.lb_cmd.finished[-1])
    assert not any(k.endswith(":leaderboard") for k in btd6._cooldowns)


def test_collect_leaderboard_stale_page_triggers_warn(monkeypatch):
    """C3：分页第 2 页实际被 stale 服务时同样触发过期提示。"""
    # fetch_body 走真实校验：榜单 URL 必须是允许列表内的主机
    race = dict(RACE_ACTIVE, leaderboard="https://data.ninjakiwi.com/btd6/races/x/leaderboard")
    lb_url = race["leaderboard"]
    page2_url = lb_url + "?page=2"
    entries_p1 = [{"displayName": f"p1_{i}", "score": 100000 + i} for i in range(50)]
    entries_p2 = [{"displayName": f"p2_{i}", "score": 200000 + i} for i in range(5)]
    btd6._cache_put(btd6.URL_RACES, [race])
    btd6._cache_put(lb_url, entries_p1)
    btd6._stale[page2_url] = entries_p2
    btd6._stale_at[page2_url] = time.monotonic() - 25 * 3600
    btd6._lb_next_cache[lb_url] = page2_url
    btd6._lb_next_cache[page2_url] = None

    async def no_http(url, timeout):
        raise AssertionError("stale 命中时不应发起网络请求")

    async def fake_refresh(u):
        return None

    monkeypatch.setattr(btd6.nkapi, "_http_get", no_http)
    monkeypatch.setattr(btd6.nkapi, "_refresh_url", fake_refresh)

    async def main():
        col = await btd6.collect.collect_leaderboard("race", "", 60)
        await asyncio.sleep(0.01)  # 让后台刷新任务执行
        return col

    col = asyncio.run(main())
    assert len(col["entries"]) == 55
    assert col["stale_note"] == btd6.STALE_WARN_TEXT


def test_map_cn_translation_in_rules_text():
    """C7：MAP_CN 接入规则文本——有译名显示中文，无译名回退原始内部名。"""
    translated = dict(META, map="Logs")
    assert "地图：原木｜" in btd6.format_rules(translated, "🏁 竞赛")
    assert "地图：三圈矿道｜" in btd6.format_rules(dict(META, map="ThreeMinesAround"), "🏁 竞赛")
    assert "地图：工匠坊｜" in btd6.format_rules(dict(META, map="Tinkerton"), "🏁 竞赛")
    # FLAT 归一化查找：带空格写法同样命中
    assert btd6.map_cn("TownCentre") == "镇中心"
    assert btd6.map_cn("Town Centre") == "镇中心"
    assert btd6.map_cn("UnknownMap") == "UnknownMap"


def test_rushgen_empty_stage_scores_warns(caplog):
    """C8：StageScores 必须为非空 list；AvailableBosses/RelicChances 为空同样告警（不抛异常）。"""
    rg = btd6.rushgen
    with caplog.at_level(logging.WARNING):
        rg._validate_constants({"bossRush": {"StageScores": [],
                                             "RandomSettings": {"TowerSettings": {}}}})
    assert any("StageScores" in r.message for r in caplog.records)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        rg._validate_constants({"bossRush": {"StageScores": [1, 2],
                                             "RandomSettings": {"TowerSettings": {},
                                                                "AvailableBosses": [],
                                                                "RelicChances": {}}}})
    assert any("AvailableBosses" in r.message for r in caplog.records)
    assert any("RelicChances" in r.message for r in caplog.records)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        rg._validate_constants({"bossRush": {"StageScores": [1], "StageRewards": [],
                                             "RandomSettings": {"TowerSettings": {}}},
                                "mapsInOrder": {}, "towersInOrder": [], "heroesInOrder": []})
    assert not caplog.records  # 正常结构无告警


def test_prewarm_odyssey_uses_html_fn_and_unified_h(monkeypatch):
    """C9：远征预热与 handle_odyssey 注入相同的 _unified_h，且 HTML 构建延迟到渲染线程。"""
    captured = {}

    async def fake_render(prefix, html_fn):
        captured["html_fn"] = html_fn
        return "x.png"

    diffs = {
        d: {"meta": {"startingHealth": 150, "_availableTowers": [{"tower": "DartMonkey", "max": 1}]},
            "maps": []}
        for d, _ in btd6._ODYSSEY_DIFFS
    }
    col = {"ev": dict(BOSS_UPCOMING), "diffs": diffs}

    async def fake_collect_overview():
        return {"races": [], "bosses": [], "cts": [],
                "odysseys": [dict(BOSS_UPCOMING, start=NOW - DAY, end=NOW + DAY)],
                "rush": [], "now": NOW}

    async def fake_collect_odyssey():
        return col

    async def fake_archive(data=None):
        return None

    monkeypatch.setattr(btd6.cards, "_render_card", fake_render)
    monkeypatch.setattr(btd6.collect, "collect_overview", fake_collect_overview)
    monkeypatch.setattr(btd6.collect, "collect_odyssey", fake_collect_odyssey)
    monkeypatch.setattr(btd6.push, "_archive_events", fake_archive)

    asyncio.run(btd6._prewarm_once())
    assert isinstance(col["diffs"]["easy"].get("_unified_h"), int)
    # html_fn 延迟构建：HTML 在渲染线程内才生成（不在协程内同步构建）
    assert captured["html_fn"]()


def test_prewarm_lb_hourly_only_ongoing(monkeypatch):
    """D2：每小时榜单对齐任务只渲染进行中活动（race+ct），未开始的 boss 跳过。"""
    rendered = []
    btd6.push._prewarm_running = False

    async def fake_render(prefix, html_fn):
        rendered.append(prefix)
        return "x.png"

    data = {"races": [RACE_ACTIVE], "bosses": [BOSS_UPCOMING], "cts": [CT_ACTIVE], "now": NOW}

    async def fake_collect():
        return data

    lb = {"head": "h", "status": "s", "entries": [(1, "a", "1:00.000")]}

    async def fake_lb(kind, variant, rows):
        return lb

    monkeypatch.setattr(btd6.cards, "_render_card", fake_render)
    monkeypatch.setattr(btd6.collect, "collect_overview", fake_collect)
    monkeypatch.setattr(btd6.collect, "collect_leaderboard", fake_lb)

    async def fake_daily_dual():
        return {"empty": "暂无每日挑战数据"}  # 每日卡预热：empty 时跳过，不渲染

    async def fake_coop():
        return {"empty": "暂无 Co-op 挑战数据"}

    monkeypatch.setattr(btd6.collect, "collect_daily_dual", fake_daily_dual)
    monkeypatch.setattr(btd6.collect, "collect_daily_coop", fake_coop)

    asyncio.run(btd6.push.btd6_prewarm_lb_hourly_job())
    assert rendered == ["btd6lb", "btd6lb"]


def test_prewarm_daily_cards_renders_both(monkeypatch, tmp_path):
    """每小时预热含每日合卡：dual 正常时渲一张；empty 跳过；取数异常吞掉不抛。"""
    rendered = []

    async def fake_dual():
        return {"variants": [{"variant": "standard", "label": "标准", "issue": "标准·第1期",
                              "meta": {"name": "d1"}, "ev": {"id": "rot1", "metadata": "m1"},
                              "map_img": ""}],
                "ev": {"id": "rot1", "metadata": "m1"}, "meta": {"name": "d1"}, "map_img": "",
                "side_img": "", "prefix": "每日挑战", "announce": "标准·第1期", "stale_note": ""}

    async def fake_render(prefix, html_fn):
        rendered.append(prefix)
        return f"/tmp/{prefix}.png"

    monkeypatch.setattr(btd6.collect, "_COOP_META_CACHE_FILE", str(tmp_path / "coop_meta.json"))
    monkeypatch.setattr(btd6.collect, "collect_daily_dual", fake_dual)
    monkeypatch.setattr(btd6.cards, "_render_card", fake_render)
    done = asyncio.run(btd6.push._prewarm_daily_cards())
    assert rendered == ["btd6daily"]
    assert done == 1

    async def boom():
        raise RuntimeError("fetch failed")

    monkeypatch.setattr(btd6.collect, "collect_daily_dual", boom)
    assert asyncio.run(btd6.push._prewarm_daily_cards()) == 0  # 异常吞掉不抛


def test_asset_data_url_dedupes_inflight(monkeypatch, tmp_path):
    """D1：同 URL 并发冷读共享同一下载任务，只发一次请求。"""
    monkeypatch.setattr(btd6.assets, "ASSET_DIR", str(tmp_path))
    calls = []

    class _Resp:
        content = b"\x89PNG\r\n\x1a\ndata"

        def raise_for_status(self):
            return None

    class _Client:
        async def get(self, url, **kw):
            calls.append(url)
            await asyncio.sleep(0.01)
            return _Resp()

    monkeypatch.setattr(btd6.nkapi, "get_http_client", lambda t, proxy=None: _Client())
    url = "https://static-api.nkstatic.com/dedup.png"
    btd6._asset_mem.clear()

    async def main():
        return await asyncio.gather(btd6._asset_data_url(url), btd6._asset_data_url(url))

    d1, d2 = asyncio.run(main())
    assert d1 == d2 and d1.startswith("data:image/png;base64,")
    assert calls == [url]
# ---------------- 收集活动（instagen + 卡片/文本/命令） ----------------

_CE_START = 1_788_213_600_000  # 2026-09 收集活动 mtgdqte8（游戏内截图核验用）
_CE_END = 1_789_423_200_000


def test_instagen_schedule_matches_game():
    """instagen 计划表与游戏内菜单逐行核验一致（BTD6 API Explorer 算法移植）。"""
    gen = btd6.generate_collection_schedule("mtgdqte8", _CE_START, _CE_END)
    assert len(gen["rotations"]) == 42  # 14 天 × 每天3轮
    # 各轮取自游戏内 Featured Insta Schedule 截图（2026/9 期）
    assert gen["rotations"][2] == ["MonkeyVillage", "SniperMonkey", "MonkeyAce", "BeastHandler"]
    assert gen["rotations"][3] == ["Mermonkey", "MortarMonkey", "TackShooter", "MonkeyBuccaneer"]
    assert gen["rotations"][7] == ["Desperado", "DartMonkey", "EngineerMonkey", "SpikeFactory"]
    assert gen["rotations"][8] == ["SpikeFactory", "BoomerangMonkey", "Skywarden", "MonkeyVillage"]
    assert gen["rotations"][15] == ["BoomerangMonkey", "Skywarden", "MonkeyVillage", "SniperMonkey"]
    # 轮换时刻：start + 8 小时 × 轮序
    assert btd6.rotation_start(_CE_START, 3) == _CE_START + btd6.ROTATION_MS * 3


def test_collectevent_collect_and_text(monkeypatch):
    ev = {"id": "mtgdqte8", "type": "collectableEvent", "name": "A Collectables Event",
          "start": _CE_START, "end": _CE_END}
    monkeypatch.setattr(btd6.nkapi, "fetch_body", _fake_fetch_factory({btd6.URL_EVENTS: [ev]}))
    now = _CE_START + btd6.ROTATION_MS * 2 + 3_600_000  # 第 2 轮中段
    col = asyncio.run(btd6.collect_collectevent(now))
    assert not col.get("empty")
    assert col["cur"] == 2
    text = btd6.collectevent_text(col)
    assert "Featured Insta" in text and "更换于" in text
    assert "猴村、狙击猴、飞机猴、驯兽师" in text  # 当前轮（第 2 轮，含 MonkeyAce 译名）
    assert "2026/09/01 06:00 - 2026/09/15 06:00" in text  # 起止含时刻（北京时间）


def test_collectevent_empty(monkeypatch):
    monkeypatch.setattr(btd6.nkapi, "fetch_body", _fake_fetch_factory({btd6.URL_EVENTS: []}))
    col = asyncio.run(btd6.collect_collectevent())
    assert "当前没有收集活动" in col.get("empty", "")


def test_collectevent_card_html(monkeypatch):
    ev = {"id": "mtgdqte8", "type": "collectableEvent", "name": "A Collectables Event",
          "start": _CE_START, "end": _CE_END}
    monkeypatch.setattr(btd6.nkapi, "fetch_body", _fake_fetch_factory({btd6.URL_EVENTS: [ev]}))
    col = asyncio.run(btd6.collect_collectevent(_CE_START + btd6.ROTATION_MS * 2))
    html = btd6.collectevent_html(col)
    assert "收集活动 · Featured Insta 计划表" in html
    assert "2026/09/01 06:00 - 2026/09/15 06:00" in html
    assert "更换于" in html  # 当前轮倒计时行
    assert "结束于" in html
    assert "instagen" in html  # 数据来源脚注


def test_handler_collect(monkeypatch):
    ev = {"id": "mtgdqte8", "type": "collectableEvent", "name": "A Collectables Event",
          "start": _CE_START, "end": _CE_END}
    monkeypatch.setattr(btd6.nkapi, "fetch_body", _fake_fetch_factory({btd6.URL_EVENTS: [ev]}))
    with pytest.raises(FinishedException):
        asyncio.run(btd6.collect_cmd.handlers[0](_ev(".btd6收集")))
    seg = btd6.collect_cmd.finished[-1]
    # 测试环境渲染被禁用（_no_render），_send_card 回退文本兜底
    assert isinstance(seg, MessageSegment) and seg.type == "text"
    assert "Featured Insta" in str(seg)


def test_handler_collect_empty(monkeypatch):
    monkeypatch.setattr(btd6.nkapi, "fetch_body", _fake_fetch_factory({btd6.URL_EVENTS: []}))
    with pytest.raises(FinishedException):
        asyncio.run(btd6.collect_cmd.handlers[0](_ev(".btd6收集")))
    seg = btd6.collect_cmd.finished[-1]  # 空态 finish 原始字符串（与其他 handler 空态一致）
    assert "当前没有收集活动" in str(seg)

# ---------------- CT 领土地图（ctmap + 卡片/文本/命令） ----------------

def test_ct_grid_layout():
    """棋盘布局与 BTD6 API Explorer ct.min.js 一致：163 地图格 + 6 出生点。"""
    grid = btd6.build_ct_grid()
    assert len(grid["tiles"]) == 163 and len(grid["spawns"]) == 6
    assert grid["tiles"]["MRX"] == (0, 0)
    assert grid["tiles"]["BAG"] == (0, 1)   # 方向B 环1 步0
    assert "FAG" not in grid["tiles"] and "FAH" in grid["tiles"]  # 出生点歧义更名
    teams = sorted(sp["team"] for sp in grid["spawns"])
    assert teams == ["A", "B", "C", "D", "E", "F"]
    assert all(sp["id"] == sp["team"] + "AA" for sp in grid["spawns"])
    for q, r in grid["tiles"].values():  # 全部落在 7 环内
        assert max(abs(q), abs(r), abs(q + r)) <= 7


_CT_BASE = btd6.URL_CT_EVENT_DATA.format(1)
_CT_EV = {"id": "ctseed1", "start": NOW - DAY, "end": NOW + 6 * DAY,
          "totalScores_player": 123, "totalScores_team": 456,
          "tiles": "https://data.ninjakiwi.com/btd6/ct/ctseed1/tiles"}
_CT_BODIES = {
    btd6.URL_CT: [_CT_EV],
    _CT_EV["tiles"]: {"id": "ctseed1", "tiles": [
        {"id": "MRX", "type": "Regular", "gameType": "LeastCash"},
        {"id": "AAA", "type": "TeamStart", "gameType": "LeastTiers"},
        {"id": "AAB", "type": "Relic - Techbot", "gameType": "LeastCash"},
    ]},
    btd6.URL_CT_EVENT_SEEDS: [None, "ctseed1"],
    _CT_BASE + "/tiles.json": {
        "MRX": {"Code": "MRX", "TileType": "Regular", "RelicType": "None",
                "GameData": {"subGameType": 8, "selectedMap": "Scrapyard",
                             "selectedMode": "Standard", "selectedDifficulty": "Medium",
                             "dcModel": {"startRules": {"round": 6, "endRound": 55},
                                         "towers": {"_items": [
                                             {"tower": "Quincy", "isHero": True, "max": 1}]}}}},
        "AAB": {"Code": "AAB", "TileType": "Regular", "RelicType": "Techbot",
                "GameData": {"subGameType": 4, "selectedMap": "Logs",
                             "dcModel": {"startRules": {"round": 6, "endRound": -1},
                                         "towers": {"_items": []}},
                             "bossData": {"bossBloon": 0, "TierCount": 3}}},
    },
    _CT_BASE + "/daily_powers.json": ["MonkeyBoost"],
    _CT_BASE + "/event_relics.json": ["Fortifried"],
}


def test_collect_ct_and_text(monkeypatch):
    monkeypatch.setattr(btd6.nkapi, "fetch_body", _fake_fetch_factory(_CT_BODIES))
    monkeypatch.setattr(btd6.nkapi, "fetch_json_raw", _fake_fetch_factory(_CT_BODIES))
    col = asyncio.run(btd6.collect_ct(NOW))
    assert not col.get("empty")
    assert col["number"] == 1 and len(col["ct_tiles"]) == 2
    text = btd6.ct_text(col)
    assert "争夺领土 #1" in text and "进行中" in text
    assert "领地 3 块" in text and "TeamStart 6" not in text  # 按主类型归并
    assert "最少现金 1" in text and "Boss 1" in text
    assert "猴子强化" in text and "酥脆加固" in text


def test_ct_card_html(monkeypatch):
    monkeypatch.setattr(btd6.nkapi, "fetch_body", _fake_fetch_factory(_CT_BODIES))
    monkeypatch.setattr(btd6.nkapi, "fetch_json_raw", _fake_fetch_factory(_CT_BODIES))
    col = asyncio.run(btd6.collect_ct(NOW))
    html = btd6.ctmap_html(col)
    assert "争夺领土 #1" in html and "剩余" in html
    assert "ct-boardimg" in html and "data:image/png;base64," in html  # PIL 棋盘整图
    assert "每日力量" in html and "btd6-ct-map" in html  # 统计页脚与来源脚注
    from plugins.btd6.cards import ctmap as ctmap_card
    assert ctmap_card._rounds_txt({"dcModel": {"startRules": {"round": 6, "endRound": 55}}}) == "6/55"
    assert ctmap_card._rounds_txt({"dcModel": {"startRules": {"round": 6, "endRound": -1}},
                                   "bossData": {"TierCount": 3}}) == "6/80+"  # Boss 格 20+20×层数


def test_ct_preset_helpers():
    """英雄图标选择与模式图标选择（simplifyTowerData 移植）。"""
    one = {"dcModel": {"towers": {"_items": [
        {"tower": "Quincy", "isHero": True, "max": 1},
        {"tower": "DartMonkey", "isHero": False, "max": 0}]}}}
    assert btd6.hero_icon_name(one) == "HeroIconQuincy"
    none = {"dcModel": {"towers": {"_items": [{"tower": "DartMonkey", "isHero": False, "max": 1}]}}}
    assert btd6.hero_icon_name(none) == "NoHeroSelected"
    chosen = {"dcModel": {"towers": {"_items": [{"tower": "ChosenPrimaryHero", "isHero": True, "max": 1}]}}}
    assert btd6.hero_icon_name(chosen) == "AllHeroesIcon"
    banned = {"dcModel": {"towers": {"_items": [
        {"tower": "Quincy", "isHero": True, "max": 0},
        {"tower": "ChosenPrimaryHero", "isHero": True, "max": 1}]}}}
    assert btd6.hero_icon_name(banned) == "AllHeroesIcon"  # max=0 是禁用英雄
    assert btd6.gametype_icon({"subGameType": 2}) == ("EventRaceBtn", 0)
    assert btd6.gametype_icon({"subGameType": 8}) == ("LeastCashIcon", 0)
    assert btd6.gametype_icon({"subGameType": 4, "bossData": {"bossBloon": 0, "TierCount": 2}}) \
        == ("BloonariusEventIcon", 2)
    assert btd6.tile_type_color("Relic") == "#D621E7"


def test_ct_preset_cards(monkeypatch):
    monkeypatch.setattr(btd6.nkapi, "fetch_body", _fake_fetch_factory(_CT_BODIES))
    monkeypatch.setattr(btd6.nkapi, "fetch_json_raw", _fake_fetch_factory(_CT_BODIES))
    col = asyncio.run(btd6.collect_ct(NOW))
    assert [name for name, _label in btd6.CT_PRESET_CARDS] == ["default", "gametypes", "maps", "heroes", "coords"]
    for name, label in btd6.CT_PRESET_CARDS:
        html = btd6.ctmap_preset_html(col, name)
        assert f"{label} 预设" in html and "ct-boardimg" in html
        assert "data:image/png;base64," in html
    text = btd6.ct_preset_text(col, "heroes")
    assert "英雄 预设" in text and "昆西×1" in text
    text2 = btd6.ct_preset_text(col, "gametypes")
    assert "最少现金 1" in text2 and "Boss 1" in text2


def test_handler_ct(monkeypatch):
    monkeypatch.setattr(btd6.nkapi, "fetch_body", _fake_fetch_factory(_CT_BODIES))
    monkeypatch.setattr(btd6.nkapi, "fetch_json_raw", _fake_fetch_factory(_CT_BODIES))
    with pytest.raises(FinishedException):
        asyncio.run(btd6.ct_cmd.handlers[0](_ev(".btd6领土")))
    seg = btd6.ct_cmd.finished[-1]
    # 测试环境渲染禁用 → 文本兜底
    assert "争夺领土 #1" in str(seg)


def test_collect_ct_empty(monkeypatch):
    monkeypatch.setattr(btd6.nkapi, "fetch_body", _fake_fetch_factory({btd6.URL_CT: []}))
    col = asyncio.run(btd6.collect_ct())
    assert "当前没有争夺领土活动" in col.get("empty", "")


def test_push_kind_odyssey_picks_current(monkeypatch, tmp_path):
    """odyssey 采样：取进行中的一期；今日漏推的根因就是这里缺分支。"""
    monkeypatch.setattr(btd6.push, "BTD6_PUSH_STATE_FILE", str(tmp_path / "state.json"))
    seen = {}

    async def fake_enqueue(kind, ev, ev_id, label):
        seen["kind"], seen["ev_id"] = kind, ev_id

    monkeypatch.setattr(btd6.push, "_enqueue_push", fake_enqueue)
    monkeypatch.setattr(btd6.push, "_push_groups", lambda: {100})
    monkeypatch.setattr(btd6.push, "get_bot", lambda: object())
    now_ms = int(time.time() * 1000)
    items = [
        {"id": "ody-old", "name": "Old", "start": now_ms - 7 * DAY, "end": now_ms - DAY},
        {"id": "ody-new", "name": "Spikey Monkeys",
         "start": now_ms - 5 * 60 * 1000, "end": now_ms + 6 * DAY},
    ]

    async def fake_fetch(url):
        return items

    monkeypatch.setattr(btd6.nkapi, "fetch_body", fake_fetch)
    asyncio.run(btd6.push._btd6_push_kind("odyssey"))
    assert seen == {"kind": "odyssey", "ev_id": "ody-new"}

    # 已推送过同一期：不再重发
    monkeypatch.setattr(btd6.push, "_last_pushed", lambda: {"odyssey": "ody-new"})
    seen.clear()
    asyncio.run(btd6.push._btd6_push_kind("odyssey"))
    assert seen == {}


def test_fetch_push_event_unknown_kind():
    assert asyncio.run(btd6.push._fetch_push_event("bogus", 0, 0)) is None


def test_push_check_parse_kind():
    assert btd6.push._parse_push_kind(".btd6推送检查 远征") == "odyssey"
    assert btd6.push._parse_push_kind(".btd6推送检查 odyssey") == "odyssey"
    assert btd6.push._parse_push_kind(".btd6推送检查 BOSS") == "boss"
    assert btd6.push._parse_push_kind(".btd6推送检查 社季") == "social"
    assert btd6.push._parse_push_kind(".btd6推送检查 社交赛季") == "social"
    assert btd6.push._parse_push_kind(".btd6推送检查") == ""
    assert btd6.push._parse_push_kind(".btd6推送检查 未知") == ""


def _owner_ev(text: str):
    return GroupMessageEvent(plain=text, user_id=10000, group_id=100, message=[])


def test_push_check_status_view(monkeypatch, tmp_path):
    monkeypatch.setattr(btd6.push, "BTD6_PUSH_STATE_FILE", str(tmp_path / "state.json"))

    async def fake_fetch(kind, now, real_now):
        return {"id": f"{kind}-cur", "name": f"{kind} name"}

    monkeypatch.setattr(btd6.push, "_fetch_push_event", fake_fetch)
    with pytest.raises(FinishedException):
        asyncio.run(btd6.push.push_check_cmd.handlers[0](_owner_ev(".btd6推送检查")))
    text = str(btd6.push.push_check_cmd.finished[-1])
    assert "用法" in text and "远征" in text and "odyssey-cur" in text


def test_push_check_force_push_current(monkeypatch, tmp_path):
    monkeypatch.setattr(btd6.push, "BTD6_PUSH_STATE_FILE", str(tmp_path / "state.json"))

    async def fake_fetch(kind, now, real_now):
        return {"id": "ody-new", "name": "Spikey Monkeys"}

    pushed = {}

    async def fake_single(kind, ev, ev_id, label, groups, *, mark_global=True):
        assert groups == {100}
        pushed["mark_global"] = mark_global

    monkeypatch.setattr(btd6.push, "_fetch_push_event", fake_fetch)
    monkeypatch.setattr(btd6.push, "_btd6_push_single", fake_single)
    monkeypatch.setattr(btd6.push, "get_bot", lambda: object())
    # 补推只发本群且不写全局已推（否则其他订阅群本期永久漏推），完成后 finish 提示
    with pytest.raises(FinishedException):
        asyncio.run(btd6.push.push_check_cmd.handlers[0](_owner_ev(".btd6推送检查 远征")))
    assert pushed["mark_global"] is False
    assert btd6.push._last_pushed().get("odyssey") != "ody-new"

    # 全局已标记过：明确告知不再重推
    btd6.push._set_last_pushed("odyssey", "ody-new")
    with pytest.raises(FinishedException):
        asyncio.run(btd6.push.push_check_cmd.handlers[0](_owner_ev(".btd6推送检查 远征")))
    assert "无需重推" in str(btd6.push.push_check_cmd.finished[-1])


def test_push_check_rejects_non_owner(monkeypatch):
    with pytest.raises(FinishedException):
        asyncio.run(btd6.push.push_check_cmd.handlers[0](_ev(".btd6推送检查")))
    assert "没有权限" in str(btd6.push.push_check_cmd.finished[-1])


async def _run_batch(monkeypatch, tmp_path, entries, groups=(100,)):
    monkeypatch.setattr(btd6.push, "BTD6_PUSH_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setattr(btd6.push, "_push_groups", lambda: set(groups))
    with btd6.push._batch_lock:
        btd6.push._pending_batch.clear()
    btd6.push._overview_already_sent.clear()
    btd6.push._batch_retries.clear()
    btd6.push._detail_delivered.clear()
    for kind, ev, ev_id, label in entries:
        btd6.push._pending_batch[kind] = (ev, ev_id, label)
    await btd6.push._flush_push_batch()


def test_push_batch_overview_sent_once_first(monkeypatch, tmp_path):
    """两类同时刷新：总览目录只发一次，且排在全部详情之前。"""
    sent = []
    render_keys = []

    class _Bot:
        async def send_group_msg(self, group_id=None, message=None, **kw):
            sent.append(str(message))

    async def fake_render(prefix, html_fn):
        render_keys.append(prefix)
        return str(tmp_path / f"{prefix}.png")

    async def fake_overview():
        return {"now": int(time.time() * 1000), "races": [], "bosses": [], "cts": [],
                "odysseys": [], "rush": [], "socials": [], "collectables": []}

    async def fake_odyssey():
        return {"diffs": {d: {"meta": {}, "maps": []} for d, _ in btd6.i18n._ODYSSEY_DIFFS}}

    monkeypatch.setattr(btd6.push, "get_bot", lambda: _Bot())
    monkeypatch.setattr(btd6.cards, "_render_card", fake_render)
    monkeypatch.setattr(btd6.cards, "overview_html", lambda data: "<html/>")
    monkeypatch.setattr(btd6.cards, "odyssey_diff_html", lambda col, d, lab: "<html/>")
    monkeypatch.setattr(btd6.collect, "collect_overview", fake_overview)
    monkeypatch.setattr(btd6.collect, "collect_odyssey", fake_odyssey)
    monkeypatch.setattr(btd6.push, "_inject_odyssey_unified_h", lambda col: None)

    asyncio.run(_run_batch(monkeypatch, tmp_path, [
        ("race", {"id": "r1", "name": "RaceX"}, "r1", "RaceX"),
        ("odyssey", {"id": "o1", "name": "OdyX"}, "o1", "OdyX"),
    ]))
    assert render_keys.count("btd6ov") == 1, "总览只应渲染一次"
    assert sent, "应有消息发出"
    assert "btd6ov.png" in sent[0], "第一条必须是总览目录"
    assert "活动已刷新" in sent[0] or "已刷新" in sent[0]
    ody_idxs = [i for i, m in enumerate(sent) if "btd6ody.png" in m]
    assert ody_idxs and all(i > 0 for i in ody_idxs), "远征详情必须在总览之后"
    assert btd6.push._last_pushed().get("race") == "r1"
    assert btd6.push._last_pushed().get("odyssey") == "o1"


def test_push_batch_renders_all_before_send(monkeypatch, tmp_path):
    """全部渲染完成之后才开始发送：渲染与发送阶段不交错。"""
    phases = []

    class _Bot:
        async def send_group_msg(self, group_id=None, message=None, **kw):
            phases.append("send")

    async def fake_render(prefix, html_fn):
        phases.append(f"render:{prefix}")
        return str(tmp_path / f"{prefix}.png")

    async def fake_daily_dual():
        return {"prefix": "每日挑战", "announce": "标准 / 高级", "meta": {},
                "variants": [], "ev": {}, "map_img": "", "side_img": ""}

    async def fake_coop():
        return {"prefix": "Co-op 挑战", "meta": {"name": "N"}, "map_img": "", "side_img": "",
                "scoring_cn": "固定种子", "kind_label": "Co-op 挑战", "stale_note": ""}

    monkeypatch.setattr(btd6.push, "get_bot", lambda: _Bot())
    monkeypatch.setattr(btd6.cards, "_render_card", fake_render)
    monkeypatch.setattr(btd6.cards, "rules_html", lambda col: "<html/>")
    monkeypatch.setattr(btd6.cards, "daily_dual_html", lambda col: "<html/>")
    monkeypatch.setattr(btd6.collect, "collect_daily_dual", fake_daily_dual)
    monkeypatch.setattr(btd6.collect, "collect_daily_coop", fake_coop)

    asyncio.run(_run_batch(monkeypatch, tmp_path, [
        ("daily", {"id": "d1", "name": "Standard"}, "d1", "Standard"),
        ("coop", {"id": "c1", "name": "coop - X"}, "c1", "coop - X"),
    ]))
    assert "send" in phases
    first_send = phases.index("send")
    assert all(p.startswith("render:") for p in phases[:first_send])
    assert first_send >= 2  # daily×1（标准+高级合卡）+ coop×1 全部渲完


def test_push_odyssey_overview_before_details(monkeypatch, tmp_path):
    """远征单类推送：先总览目录，再三张难度分图（修复原先顺序颠倒）。"""
    monkeypatch.setattr(btd6.push, "BTD6_PUSH_STATE_FILE", str(tmp_path / "state.json"))
    sent = []

    class _Bot:
        async def send_group_msg(self, group_id=None, message=None, **kw):
            sent.append(str(message))

    async def fake_render(prefix, html_fn):
        return str(tmp_path / f"{prefix}.png")

    async def fake_overview():
        return {"now": 0, "races": [], "bosses": [], "cts": [], "odysseys": [],
                "rush": [], "socials": [], "collectables": []}

    async def fake_odyssey():
        return {"diffs": {d: {"meta": {}, "maps": []} for d, _ in btd6.i18n._ODYSSEY_DIFFS}}

    monkeypatch.setattr(btd6.push, "get_bot", lambda: _Bot())
    monkeypatch.setattr(btd6.cards, "_render_card", fake_render)
    monkeypatch.setattr(btd6.cards, "overview_html", lambda data: "<html/>")
    monkeypatch.setattr(btd6.cards, "odyssey_diff_html", lambda col, d, lab: "<html/>")
    monkeypatch.setattr(btd6.collect, "collect_overview", fake_overview)
    monkeypatch.setattr(btd6.collect, "collect_odyssey", fake_odyssey)
    monkeypatch.setattr(btd6.push, "_inject_odyssey_unified_h", lambda col: None)

    asyncio.run(btd6.push._btd6_push_single(
        "odyssey", {"id": "o1", "name": "Spikey"}, "o1", "Spikey", {100}))
    assert sent, "应有消息发出"
    assert "btd6ov.png" in sent[0], "第一条必须是总览目录"
    assert any("btd6ody.png" in m for m in sent[1:]), "难度分图应在总览之后"


def test_prewarm_coop_card(monkeypatch, tmp_path):
    """Co-op 卡预热：有数据渲染一张；空态/异常不抛。"""

    async def fake_coop():
        return {"prefix": "Co-op 挑战", "meta": {"name": "N"}}

    async def fake_empty():
        return {"empty": "暂无"}

    async def fake_render(prefix, html_fn):
        return str(tmp_path / "c.png")

    monkeypatch.setattr(btd6.collect, "collect_daily_coop", fake_coop)
    monkeypatch.setattr(btd6.cards, "_render_card", fake_render)
    monkeypatch.setattr(btd6.cards, "rules_html", lambda col: "<html/>")
    assert asyncio.run(btd6.push._prewarm_coop_card()) is True

    monkeypatch.setattr(btd6.collect, "collect_daily_coop", fake_empty)
    assert asyncio.run(btd6.push._prewarm_coop_card()) is False

    async def boom():
        raise RuntimeError("x")

    monkeypatch.setattr(btd6.collect, "collect_daily_coop", boom)
    assert asyncio.run(btd6.push._prewarm_coop_card()) is False


def test_push_partial_detail_fail_does_not_mark_kind(monkeypatch, tmp_path):
    """P1 回归：总览成功但远征详情全失败时，只标记竞速，远征回填待重试。"""
    monkeypatch.setattr(btd6.push, "BTD6_PUSH_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setattr(btd6.push, "_push_groups", lambda: {100})
    btd6.push._overview_already_sent.clear()
    sent = []

    class _Bot:
        async def send_group_msg(self, group_id=None, message=None, **kw):
            s = str(message)
            sent.append(s)
            if "btd6ody.png" in s:
                raise RuntimeError("image send failed")

    async def fake_render(prefix, html_fn):
        return str(tmp_path / f"{prefix}.png")

    async def fake_overview():
        return {"now": 0, "races": [], "bosses": [], "cts": [], "odysseys": [],
                "rush": [], "socials": [], "collectables": []}

    async def fake_odyssey():
        return {"diffs": {d: {"meta": {}, "maps": []} for d, _ in btd6.i18n._ODYSSEY_DIFFS}}

    monkeypatch.setattr(btd6.push, "get_bot", lambda: _Bot())
    monkeypatch.setattr(btd6.cards, "_render_card", fake_render)
    monkeypatch.setattr(btd6.cards, "overview_html", lambda data: "<html/>")
    monkeypatch.setattr(btd6.cards, "odyssey_diff_html", lambda col, d, lab: "<html/>")
    monkeypatch.setattr(btd6.collect, "collect_overview", fake_overview)
    monkeypatch.setattr(btd6.collect, "collect_odyssey", fake_odyssey)
    monkeypatch.setattr(btd6.push, "_inject_odyssey_unified_h", lambda col: None)

    with btd6.push._batch_lock:
        btd6.push._pending_batch.clear()
        btd6.push._pending_batch["race"] = ({"id": "r1", "name": "RaceX"}, "r1", "RaceX")
        btd6.push._pending_batch["odyssey"] = ({"id": "o1", "name": "OdyX"}, "o1", "OdyX")
    asyncio.run(btd6.push._flush_push_batch())

    last = btd6.push._last_pushed()
    assert last.get("race") == "r1"
    assert last.get("odyssey") is None  # 详情失败不得标记
    assert "odyssey" in btd6.push._pending_batch  # 回填待重试
    assert "odyssey" in btd6.push._overview_already_sent  # 重试跳过总览

    # 重试远征：不应再发总览
    sent.clear()
    asyncio.run(btd6.push._flush_push_batch())
    assert any("btd6ody" in s or "远征" in s for s in sent)
    assert not any("btd6ov.png" in s for s in sent)


def test_push_render_failure_puts_back(monkeypatch, tmp_path):
    """P2 回归：kind 渲染失败必须回填缓冲，不得静默丢弃。"""
    monkeypatch.setattr(btd6.push, "BTD6_PUSH_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setattr(btd6.push, "_push_groups", lambda: {100})
    btd6.push._overview_already_sent.clear()

    class _Bot:
        async def send_group_msg(self, group_id=None, message=None, **kw):
            pass

    async def fake_render(prefix, html_fn):
        if prefix == "btd6coop":
            raise RuntimeError("render boom")
        return str(tmp_path / f"{prefix}.png")

    async def fake_coop():
        return {"prefix": "Co-op 挑战", "meta": {"name": "N"}}

    monkeypatch.setattr(btd6.push, "get_bot", lambda: _Bot())
    monkeypatch.setattr(btd6.cards, "_render_card", fake_render)
    monkeypatch.setattr(btd6.cards, "rules_html", lambda col: "<html/>")
    monkeypatch.setattr(btd6.collect, "collect_daily_coop", fake_coop)

    with btd6.push._batch_lock:
        btd6.push._pending_batch.clear()
        btd6.push._pending_batch["coop"] = ({"id": "c1", "name": "coop - N"}, "c1", "coop - N")
    asyncio.run(btd6.push._flush_push_batch())
    assert "coop" in btd6.push._pending_batch
    assert btd6.push._last_pushed().get("coop") is None


def test_kind_push_ok_rules():
    """_kind_push_ok：详情类看 detail_ok，纯总览类看 overview_ok。"""
    assert btd6.push._kind_push_ok("race", {"overview": "p.png", "details": []},
                                   {"overview_ok": True, "detail_ok": {}}) is True
    assert btd6.push._kind_push_ok("race", {"overview": "p.png", "details": []},
                                   {"overview_ok": False, "detail_ok": {}}) is False
    assert btd6.push._kind_push_ok("odyssey", {"overview": "p.png", "details": [("t", "d.png")]},
                                   {"overview_ok": True, "detail_ok": {"odyssey": False}}) is False
    assert btd6.push._kind_push_ok("odyssey", {"overview": "p.png", "details": [("t", "d.png")]},
                                   {"overview_ok": False, "detail_ok": {"odyssey": True}}) is True


def test_push_social_text_only_and_active_only(monkeypatch, tmp_path):
    """社季推送：只取进行中的一期；payload 为纯文本（无总览/无图）。"""
    monkeypatch.setattr(btd6.push, "BTD6_PUSH_STATE_FILE", str(tmp_path / "state.json"))
    now_ms = int(time.time() * 1000)
    items = [
        {"type": "socialseason", "id": "soc-old", "name": "Old Season",
         "start": now_ms - 30 * DAY, "end": now_ms - DAY},
        {"type": "socialseason", "id": "soc-cur", "name": "Play With Friends",
         "start": now_ms - 2 * 60 * 1000, "end": now_ms + 14 * DAY},
        {"type": "socialseason", "id": "soc-next", "name": "Future",
         "start": now_ms + DAY, "end": now_ms + 20 * DAY},
        {"type": "bossRush", "id": "rush1", "name": "Rush",
         "start": now_ms - DAY, "end": now_ms + DAY},
    ]

    async def fake_fetch(url):
        return items

    monkeypatch.setattr(btd6.nkapi, "fetch_body", fake_fetch)
    ev = asyncio.run(btd6.push._fetch_push_event("social", now_ms, now_ms))
    assert ev and ev["id"] == "soc-cur"

    sent = []

    class _Bot:
        async def send_group_msg(self, group_id=None, message=None, **kw):
            sent.append(str(message))

    def boom_render(*a, **k):
        raise AssertionError("社季推送不应渲染卡片")

    monkeypatch.setattr(btd6.push, "get_bot", lambda: _Bot())
    monkeypatch.setattr(btd6.cards, "_render_card", boom_render)
    asyncio.run(btd6.push._btd6_push_single(
        "social", ev, "soc-cur", "Play With Friends", {100}))
    assert sent and "社交赛季已开启：Play With Friends" in sent[0]
    assert btd6.push._last_pushed().get("social") == "soc-cur"


def test_send_push_batch_skips_delivered_groups(monkeypatch, tmp_path):
    """回归：重试轮按 delivered 记账只补发失败群——坏群不再让健康群重复收推送。"""
    sent = []

    class _Bot:
        async def send_group_msg(self, group_id=None, message=None, **kw):
            sent.append(group_id)

    monkeypatch.setattr(btd6.push, "get_bot", lambda: _Bot())
    payload = {"overview": None, "announce": "", "label": "OdyX", "details": [("远征已刷新", None)]}
    result = asyncio.run(btd6.push._send_push_batch(
        [("odyssey", "ody-1", payload)], {100, 200}, {"odyssey:0": {100}}))
    assert sent == [200]
    assert result["detail_all"]["odyssey"] is True


def test_flush_retry_requeues_then_gives_up(monkeypatch, tmp_path):
    """回归：未完整送达先回填重试（计预算），超过 _PUSH_RETRY_MAX 后放弃不再回填。"""
    monkeypatch.setattr(btd6.push, "BTD6_PUSH_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setattr(btd6.push, "_push_groups", lambda: {100})

    async def fake_render(kind, ev, label, overview_path=None):
        return {"overview": None, "announce": "", "label": label, "details": [("t", None)]}

    async def fake_send(payloads, groups, delivered=None):
        return {"overview_ok": False,
                "detail_ok": {k: False for k, _i, _p in payloads},
                "overview_all": False,
                "detail_all": {k: False for k, _i, _p in payloads}}

    monkeypatch.setattr(btd6.push, "get_bot", lambda: object())
    monkeypatch.setattr(btd6.push, "_render_kind_payload", fake_render)
    monkeypatch.setattr(btd6.push, "_send_push_batch", fake_send)
    monkeypatch.setattr(btd6.push, "_PUSH_BATCH_DELAY_S", 0.0)
    with btd6.push._batch_lock:
        btd6.push._pending_batch.clear()
    btd6.push._batch_retries.clear()
    btd6.push._pending_batch["odyssey"] = ({"id": "ody-x", "name": "S"}, "ody-x", "S")

    asyncio.run(btd6.push._flush_push_batch())
    assert btd6.push._pending_batch.get("odyssey") is not None  # 预算内：回填重试
    assert btd6.push._batch_retries[("odyssey", "ody-x")] == 1

    asyncio.run(btd6.push._flush_push_batch())
    assert btd6.push._batch_retries[("odyssey", "ody-x")] == 2

    btd6.push._batch_retries[("odyssey", "ody-x")] = btd6.push._PUSH_RETRY_MAX
    asyncio.run(btd6.push._flush_push_batch())
    assert "odyssey" not in btd6.push._pending_batch  # 超上限：放弃
    assert btd6.push._last_pushed().get("odyssey") != "ody-x"  # 未误标成功
    btd6.push._batch_retries.pop(("odyssey", "ody-x"), None)


def test_flush_give_up_clears_overview_skip(monkeypatch, tmp_path):
    """回归：纯总览类（race）部分群失败时——M3 按群记账后重试轮跳过已送达的
    健康群（不再重复收总览），坏群持续重试；give-up 后必须清 _overview_already_sent，
    否则该类后续所有期次被永久静默。"""
    monkeypatch.setattr(btd6.push, "BTD6_PUSH_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setattr(btd6.push, "_push_groups", lambda: {100, 200})

    sent_groups = []

    class _Bot:
        async def send_group_msg(self, group_id=None, message=None, **kw):
            if group_id == 200:
                raise RuntimeError("broken group")
            sent_groups.append(group_id)

    async def fake_render(prefix, html_fn):
        return str(tmp_path / f"{prefix}.png")

    async def fake_overview():
        return {"now": 0, "races": [], "bosses": [], "cts": [], "odysseys": [],
                "rush": [], "socials": [], "collectables": []}

    monkeypatch.setattr(btd6.push, "get_bot", lambda: _Bot())
    monkeypatch.setattr(btd6.cards, "_render_card", fake_render)
    monkeypatch.setattr(btd6.push.collect, "collect_overview", fake_overview)
    monkeypatch.setattr(btd6.push, "_PUSH_BATCH_DELAY_S", 0.0)
    with btd6.push._batch_lock:
        btd6.push._pending_batch.clear()
    btd6.push._overview_already_sent.clear()
    btd6.push._batch_retries.clear()
    btd6.push._pending_batch["race"] = ({"id": "r1", "name": "RaceX"}, "r1", "RaceX")

    for _ in range(4):  # 3 轮预算 + 第 4 轮触发 give-up
        asyncio.run(btd6.push._flush_push_batch())
    assert "race" not in btd6.push._pending_batch  # 超限放弃
    assert "race" not in btd6.push._overview_already_sent  # 标记已清，后续期次可正常推
    assert btd6.push._last_pushed().get("race") != "r1"  # 未误标成功
    # 健康群 100 首轮收到总览后，重试轮按群记账跳过（不再重复收）；坏群 200 永远发不出
    assert sent_groups.count(100) == 1 and 200 not in sent_groups
    btd6.push._batch_retries.pop(("race", "r1"), None)


def test_daily_dual_html_smoke():
    """每日 bdual 合卡：双面板期号标签/地图名/stale 注记齐全。"""
    meta = {"name": "Standard 2954: X", "map": "Tree Stump", "difficulty": "medium",
            "mode": "", "startingCash": 650, "lives": 150, "maxLives": 200,
            "startRound": 1, "endRound": 40, "maxTowers": 0, "maxParagons": 0,
            "_towers": [], "metadata": "https://meta/2954"}
    col = {"variants": [
        {"variant": "standard", "label": "标准", "issue": "标准·第2954期",
         "meta": meta, "ev": {"id": "rot2954_0912", "name": "Standard 2954: X"},
         "map_img": "", "scoring_cn": ""},
        {"variant": "advanced", "label": "高级", "issue": "高级·第2941期",
         "meta": dict(meta, name="Advanced 2941: Y"),
         "ev": {"id": "adv2941_0912", "name": "Advanced 2941: Y"},
         "map_img": "", "scoring_cn": ""},
        {"variant": "coop", "label": "Co-op", "issue": "Co-op 挑战",
         "meta": dict(meta, name="coop - Z"), "ev": {"id": "coop123_x", "name": "coop - Z"},
         "map_img": "", "scoring_cn": ""},
    ], "meta": meta, "map_img": "", "side_img": "", "stale_note": "stale!"}
    html = btd6.daily_dual_html(col)
    assert "每日挑战情报" in html
    assert "标准·第2954期" in html and "高级·第2941期" in html
    assert "Co-op 挑战" in html  # coop 全宽面板
    assert "Tree Stump" in html  # 面板自带地图名
    assert "stale!" in html


def test_daily_dual_html_empty():
    assert "暂无每日挑战数据" in btd6.daily_dual_html({"empty": "暂无每日挑战数据"})


def test_coop_not_standalone_pushed():
    """Co-op 不再独立采样/补检推送：三面板已并入每日推送卡（2026-10-04 用户决策）。
    _btd6_push_single("coop") 手动补推与 collect_daily_coop 预热保留。"""
    import inspect

    src = inspect.getsource(btd6.push)
    assert "btd6_push_coop" not in src  # 三个 cron 采样任务已移除
    assert '_btd6_push_kind("coop")' not in src  # 无直接 coop 采样调用
    assert '"coop"' in src  # _BTD6_PUSH_KINDS 仍保留：last_pushed 过滤/手动补推兼容


def test_boss_dual_title_cn_and_hero_no_badge():
    """Boss 合卡：标题用汉化名且不带层数数字；英雄不打 ×1 角标。"""
    meta = {"name": "Bloonarius 300", "map": "Cubism", "difficulty": "hard", "mode": "standard",
            "startRound": 20, "endRound": 100, "startingCash": 650, "lives": 150,
            "maxTowers": 0, "maxParagons": 0,
            "_towers": [{"tower": "Quincy", "isHero": True, "max": 1},
                        {"tower": "DartMonkey", "max": 1},
                        {"tower": "BombShooter"}]}
    col = {"ev": {"bossType": "Bloonarius", "name": "Bloonarius 300", "id": "boss123_0926"},
           "variants": [{"variant": "standard", "label": "标准", "meta": meta},
                        {"variant": "elite", "label": "精英", "meta": dict(meta)}],
           "meta": meta, "side_img": "", "map_img": "", "stale_note": ""}
    html = btd6.boss_dual_html(col)
    assert "BOSS情报 - 布隆纳留斯" in html  # 汉化名
    assert "Bloonarius 300" not in html  # 英文原名+数字不再出现
    assert "昆西 · ×1" not in html  # 英雄 max=1 不打角标
    assert "飞镖猴 · ×1" in html  # 非英雄限购（max=1）仍显示 ×1

# ---------------- 2026-09-27 审查修复回归 ----------------

def test_push_kind_catchup_pushes_unpushed_ongoing(monkeypatch, tmp_path):
    """H1 回归：错过 12 分钟刷新窗口的未推送新活动，后续采样必须补推，
    不得被 last_pushed 里的旧期 id 短路（旧行为导致整期漏推）。"""
    monkeypatch.setattr(btd6.push, "BTD6_PUSH_STATE_FILE", str(tmp_path / "state.json"))
    btd6.push._set_last_pushed("race", "old_event_id")

    now = int(time.time() * 1000)
    ev = {"id": "new_event_id", "name": "New Race", "type": "race",
          "start": now - 2 * 3600 * 1000, "end": now + 3 * 86400 * 1000}

    async def fake_fetch(kind, now_ms, real_now):
        return ev

    async def fake_enqueue(kind, ev_arg, ev_id, label):
        enqueued.append((kind, ev_id))

    enqueued = []
    monkeypatch.setattr(btd6.push, "_fetch_push_event", fake_fetch)
    monkeypatch.setattr(btd6.push, "_push_groups", lambda: {100})
    monkeypatch.setattr(btd6.push, "get_bot", lambda: object())
    monkeypatch.setattr(btd6.push, "_enqueue_push", fake_enqueue)
    asyncio.run(btd6.push._btd6_push_kind("race"))
    assert enqueued == [("race", "new_event_id")]


def test_push_kind_window_no_dup_for_same_id(monkeypatch, tmp_path):
    """同 id 已推送在窗口外仍被去重（不因 H1 修复引入重推）。"""
    monkeypatch.setattr(btd6.push, "BTD6_PUSH_STATE_FILE", str(tmp_path / "state.json"))
    now = int(time.time() * 1000)
    ev = {"id": "same_id", "name": "R", "start": now - 3600 * 1000,
          "end": now + 86400 * 1000}
    btd6.push._set_last_pushed("race", "same_id")

    async def fake_fetch(kind, now_ms, real_now):
        return ev

    enqueued = []
    async def fake_enqueue(kind, ev_arg, ev_id, label):
        enqueued.append(ev_id)

    monkeypatch.setattr(btd6.push, "_fetch_push_event", fake_fetch)
    monkeypatch.setattr(btd6.push, "_push_groups", lambda: {100})
    monkeypatch.setattr(btd6.push, "_enqueue_push", fake_enqueue)
    asyncio.run(btd6.push._btd6_push_kind("race"))
    assert enqueued == []


def test_parse_rows_huge_digit_token():
    """M9 回归：超长数字 token 触发 int() 位数上限时忽略该参数，不崩。"""
    assert btd6.parse_rows(["5" * 5000]) == btd6.nkapi.DEFAULT_ROWS
    assert btd6.parse_rows(["3", "5" * 5000]) == 3


def test_collect_daily_meta_not_dict(monkeypatch):
    """M7 回归：metadata 拉到非 dict 时降级空 meta，不再 AttributeError。"""
    bodies = {
        btd6.URL_DAILY: [{"id": "Standard20240101", "name": "Standard 20240101",
                          "metadata": "https://x.test/meta"}],
        "https://x.test/meta": ["not", "a", "dict"],
    }
    monkeypatch.setattr(btd6.nkapi, "fetch_body", _fake_fetch_factory(bodies))
    col = asyncio.run(btd6.collect_daily(False, now_ms=1790000000000))
    assert col.get("meta") == {}
    assert "map_img" in col


def test_shell_css_no_double_brace():
    """M5 回归：_shell 输出的 CSS 不得包含 {{（四重花括号曾致 13 条规则失效）。"""
    assert "{{" not in btd6.help_html()


def test_boss_leaderboard_probe_height(monkeypatch, tmp_path):
    """Boss 榜页面高度走探针实测：@page 高度 = 实测内容底部 + 余量
    （修复行高公式低估导致最后一名被页面底边裁掉）。"""
    import re as _re
    import common as bot_common

    def fake_render(html, prefix, cache_dir, max_age=120, dpi=120):
        return str(tmp_path / f"{prefix}.png")

    monkeypatch.setattr(bot_common, "render_html_to_png", fake_render)
    monkeypatch.setattr(btd6.cards.rules, "_daily_content_bottom_css",
                        lambda png, dpi, stops=None: 2400)
    col = {"kind": "boss", "variant": "standard", "head": "h", "status": "s",
           "entries_detailed": [
               {"rank": i, "name": f"p{i}", "score": str(100 + i)}
               for i in range(1, 26)]}
    html = btd6.leaderboard_html(col)
    m = _re.search(r"size: (\d+)px (\d+)px", html)
    assert m and int(m.group(2)) == 2424  # 2400 + margin 24（宽度为 ODYSSEY_CARD_W=800）


def test_leaderboard_boss_kind_routes_to_explorer_layout():
    """接线：collect 返回 kind=boss 后 Boss 榜走 Explorer 版式（原为死路由）。"""
    col = {"kind": "boss", "variant": "standard", "head": "h", "status": "s",
           "entries": [(1, "PlayerA", "1:00.000")], "img": "", "stale_note": ""}
    html = btd6.leaderboard_html(col)
    assert "<table class='exlb-table'>" in html and "PlayerA" in html  # Explorer 表格版式
    html2 = btd6.leaderboard_html({"kind": "race", "head": "h2", "status": "s2",
                                   "entries": [(1, "a", "1:00")]})
    assert "<table class='exlb-table'>" not in html2 and "<div class='lb-row'>" in html2  # 非 Boss 保持紧凑布局


def test_odyssey_power_dirty_max_no_crash():
    """L 回归：availablePowers.max 为非数字字符串时不炸卡（含 IAP 紫色力量渲染）。"""
    meta = {"startingHealth": 150,
            "_availableTowers": [{"tower": "DartMonkey", "max": 1}],
            "_availablePowers": [{"power": "CashDrop", "max": "abc"}],
            "_rewards": []}
    html = btd6._odyssey_available_html(meta)
    assert "ody-power-tile" in html


def test_prewarm_once_returns_bool(monkeypatch, tmp_path):
    """L 回归：_prewarm_once 返回是否真执行（供手动预热如实回执）。"""
    monkeypatch.setattr(btd6.push, "_prewarm_running", True)
    assert asyncio.run(btd6.push._prewarm_once()) is False

def test_send_push_batch_overview_accounting(monkeypatch, tmp_path):
    """M3 回归：总览按群记账写入 delivered["__ov__"] 并在重试轮生效——
    健康群不重复收总览，坏群补收（原修复漏了写回，记账恒为空）。"""
    card = tmp_path / "ov.png"
    card.write_bytes(b"PNG")
    payloads = [("race", "ev1", {"overview": str(card), "announce": "已刷新",
                                  "label": "竞赛", "details": []})]

    class _Bot:
        def __init__(self, fail_gids):
            self.fail_gids = fail_gids
            self.sent = {}

        async def send_group_msg(self, group_id=None, message=None, **kw):
            self.sent[group_id] = self.sent.get(group_id, 0) + 1
            if group_id in self.fail_gids:
                raise RuntimeError("send fail")

    bot1 = _Bot(fail_gids={2})
    monkeypatch.setattr(btd6.push, "get_bot", lambda: bot1)
    delivered: dict = {}
    result = asyncio.run(btd6.push._send_push_batch(payloads, {1, 2}, delivered))
    assert result["overview_ok"] is True and result["overview_all"] is False
    assert delivered["__ov__"] == {1}  # 关键断言：记账已写回

    bot2 = _Bot(fail_gids=set())
    monkeypatch.setattr(btd6.push, "get_bot", lambda: bot2)
    result2 = asyncio.run(btd6.push._send_push_batch(payloads, {1, 2}, delivered))
    assert result2["overview_all"] is True
    assert bot2.sent.get(1, 0) == 0  # 健康群跳过，不再重收
    assert bot2.sent.get(2, 0) == 1  # 坏群补收


# ---------------- 2026-09-29 审查修复回归 ----------------

def test_push_race_fail_not_marked_by_stale_payload(monkeypatch, tmp_path):
    """回归：重试标记必须看当前 kind 自己的 payload（p.get("details")），
    不得用渲染循环残留的最后一个 payload——同批「纯总览类 race 发送失败 +
    带详情类 coop 最后渲染」时，race 会被误标 skip-overview，重试轮零条消息
    直至放弃，本期推送静默丢失。"""
    sent = []

    class _Bot:
        async def send_group_msg(self, group_id=None, message=None, **kw):
            if group_id == 200:
                raise RuntimeError("group 200 unreachable")
            sent.append((group_id, str(message)))

    async def fake_render(prefix, html_fn):
        return str(tmp_path / f"{prefix}.png")

    async def fake_overview():
        return {"now": int(time.time() * 1000), "races": [], "bosses": [], "cts": [],
                "odysseys": [], "rush": [], "socials": [], "collectables": []}

    async def fake_coop():
        return {"prefix": "Co-op 挑战", "meta": {"name": "CoopX"}, "map_img": "",
                "side_img": "", "scoring_cn": "固定种子", "kind_label": "Co-op 挑战",
                "stale_note": ""}

    monkeypatch.setattr(btd6.push, "get_bot", lambda: _Bot())
    monkeypatch.setattr(btd6.cards, "_render_card", fake_render)
    monkeypatch.setattr(btd6.cards, "overview_html", lambda data: "<html/>")
    monkeypatch.setattr(btd6.collect, "collect_overview", fake_overview)
    monkeypatch.setattr(btd6.collect, "collect_daily_coop", fake_coop)

    asyncio.run(_run_batch(monkeypatch, tmp_path, [
        ("race", {"id": "r1", "name": "RaceX"}, "r1", "RaceX"),
        ("coop", {"id": "c1", "name": "coop - CoopX"}, "c1", "coop - CoopX"),
    ], groups=(100, 200)))

    # 核心：race 失败后不得被误标 skip-overview（旧 bug 借 coop 残留 payload 的 details 误标）
    assert "race" not in btd6.push._overview_already_sent
    assert "coop" not in btd6.push._overview_already_sent
    # 两类都留在缓冲等待重试，且均未标记已推
    assert "race" in btd6.push._pending_batch
    assert "coop" in btd6.push._pending_batch
    assert btd6.push._last_pushed().get("race") is None
    assert btd6.push._last_pushed().get("coop") is None


def test_http_get_uses_proxy_and_falls_back_to_direct(monkeypatch):
    """取数默认走 clash 代理；连接类失败（代理挂了）自动回退直连一次，
    clash 停机时功能不中断（与 llm_price 时代的代理回退口径一致）。"""
    calls = []

    class _Resp:
        status_code = 200
        content = b"{}"

        def raise_for_status(self):
            return None

        def json(self):
            return {}

    class _ProxyClient:
        async def get(self, url, timeout=None):
            calls.append(("proxy", url))
            raise btd6.nkapi.httpx.ConnectError("clash down")

    class _DirectClient:
        async def get(self, url, timeout=None):
            calls.append(("direct", url))
            return _Resp()

    def fake_get_http_client(timeout=30.0, proxy=None):
        return _ProxyClient() if proxy else _DirectClient()

    monkeypatch.setattr(btd6.nkapi, "get_http_client", fake_get_http_client)
    monkeypatch.setenv("BTD6_PROXY", "http://127.0.0.1:7890")
    resp = asyncio.run(btd6._http_get(btd6.URL_RACES, 20))
    assert calls == [("proxy", btd6.URL_RACES), ("direct", btd6.URL_RACES)]
    assert resp.status_code == 200


def test_http_get_read_timeout_no_fallback(monkeypatch):
    """读取超时不回退直连：超时说明已到达上游，回退只会重复打一次 API。
    （ConnectError 回退已在上一条覆盖，这里补齐边界。）"""
    calls = []

    class _ProxyClient:
        async def get(self, url, timeout=None):
            calls.append(("proxy", url))
            raise btd6.nkapi.httpx.ReadTimeout("slow upstream")

    monkeypatch.setattr(btd6.nkapi, "get_http_client", lambda t=30.0, proxy=None: _ProxyClient())
    monkeypatch.setenv("BTD6_PROXY", "http://127.0.0.1:7890")
    with pytest.raises(btd6.nkapi.httpx.ReadTimeout):
        asyncio.run(btd6._http_get(btd6.URL_RACES, 20))
    assert calls == [("proxy", btd6.URL_RACES)]


def test_http_get_proxy_disabled_by_env(monkeypatch):
    """BTD6_PROXY 设为空串时完全直连，不尝试代理。"""
    calls = []

    class _Resp:
        status_code = 200
        content = b"{}"

        def raise_for_status(self):
            return None

        def json(self):
            return {}

    class _DirectClient:
        async def get(self, url, timeout=None):
            calls.append(("direct", url))
            return _Resp()

    monkeypatch.setattr(btd6.nkapi, "get_http_client", lambda t=30.0, proxy=None: _DirectClient())
    monkeypatch.setenv("BTD6_PROXY", "")
    asyncio.run(btd6._http_get(btd6.URL_RACES, 20))
    assert calls == [("direct", btd6.URL_RACES)]


def test_boss_dual_ended_badge_and_source_hint():
    """回退展示已结束活动时：标题带「已结束」徽章 + NK 数据源滞后提示。"""
    col = {"ev": {"bossType": "Bloonarius", "name": "Bloonarius 300", "id": "boss123_0926",
                  "start": int(time.time() * 1000) - 5 * 86_400_000,
                  "end": int(time.time() * 1000) - 86_400_000},
           "variants": [], "meta": {}, "side_img": "", "map_img": ""}
    html = btd6.boss_dual_html(col)
    assert "bdual-badge-off" in html and "已结束" in html
    assert "NK 数据源尚未收录" in html


def test_boss_dual_ongoing_badge_no_hint():
    """进行中活动：带「进行中」徽章，不出现数据源提示。"""
    now_ms = int(time.time() * 1000)
    col = {"ev": {"bossType": "Bloonarius", "name": "Bloonarius 300", "id": "boss123_0926",
                  "start": now_ms - 86_400_000, "end": now_ms + 4 * 86_400_000},
           "variants": [], "meta": {}, "side_img": "", "map_img": ""}
    html = btd6.boss_dual_html(col)
    assert "bdual-badge-on" in html and "进行中" in html
    assert "NK 数据源尚未收录" not in html


def test_coop_meta_cache_reuse_within_period(monkeypatch, tmp_path):
    """Co-op 期内复用：元数据 404 时同 id 命中缓存继续展示；id 换新且无缓存才报未开放。"""
    monkeypatch.setattr(btd6.collect, "_COOP_META_CACHE_FILE", str(tmp_path / "coop_meta.json"))
    meta_url = "https://data.ninjakiwi.com/btd6/challenges/challenge/coopmul35fnc"
    ev = {"name": "coop - X", "id": "coopmul35fnc", "createdAt": 1, "metadata": meta_url}

    async def fail_meta(url):
        if url == meta_url:
            raise RuntimeError("NK API 返回异常: No challenge with that ID exists")
        return [ev]

    monkeypatch.setattr(btd6.nkapi, "fetch_body", fail_meta)
    ok = {"name": "X coop", "map": "Resort"}
    btd6.collect._save_coop_meta_cache("coopmul35fnc", ok)
    col = asyncio.run(btd6.collect.collect_daily_coop())
    assert col.get("prefix") == "Co-op 挑战" and col.get("meta") == ok
    assert "期内缓存" in str(col.get("stale_note"))

    # 新一期 id：缓存 id 不匹配 → 不复用，明确提示未开放
    ev_new = {**ev, "id": "coopnew001"}
    async def fake_list_new(url):
        return [ev_new]

    monkeypatch.setattr(btd6.nkapi, "fetch_body", fake_list_new)
    col2 = asyncio.run(btd6.collect.collect_daily_coop())
    assert "尚未开放" in str(col2.get("empty"))

