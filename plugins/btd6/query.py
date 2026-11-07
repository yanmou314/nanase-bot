""".cx 查询菜单：编号逐级选择，叶子节点发送预渲染波次长图。

菜单树数据驱动（MENU_TREE）：新增条目只需扩树，叶子挂 (回合组名, 渲染前缀, 副标题)。
波次长图用本地回合组快照（roundsets）+ 既有卡片管线（cards._render_card）渲染，
内容哈希缓存：数据/版式不变时二次发送零渲染开销；机器人连接 15 秒后后台预热，
命令到达时通常可直接命中缓存秒发；渲染失败自动回退纯文本摘要。

交互：
    .cx            → 主菜单（1. 气球波次）
    回复 1         → 气球波次子菜单（1. 点击波次 2. 替代波次）
    回复 1 / 2     → 发送对应波次长图（DefaultRoundSet / AlternateRoundSet）
    回复 0         → 退出菜单；120 秒无操作自动失效；按群+用户隔离

注：显示名沿用群内习惯——「点击波次」= 官方普通回合组 DefaultRoundSet，
「替代波次」= 替代气球回合（ABR）AlternateRoundSet；改名只动 MENU_TREE。

依赖方向遵守模块地图（util → nkapi → assets → collect → cards → handlers）：
query 是顶层消费者，不反被依赖；气球图标映射复用 cards/rules.py 既有实现。
"""
import asyncio
import logging
import time
from pathlib import Path

from nonebot import get_driver, on_command, on_regex
from nonebot.adapters.onebot.v11 import MessageEvent, MessageSegment

from . import assets, cards as cards_mod, nkapi, roundsets, util

_logger = logging.getLogger(__name__)


# ---------------- 菜单树（数据驱动；加条目只改这里） ----------------

MENU_TREE: dict = {
    "root": {
        "title": "查询菜单",
        "children": {"1": "waves"},
    },
    "waves": {
        "title": "气球波次",
        "children": {"1": "waves_click", "2": "waves_alt"},
    },
    # 叶子节点 image = (roundsets 回合组名, 渲染 prefix, 副标题)
    # prefix 带下划线（btd6cx_*）：按 cards/_render_card_sync 的 "_" 前第一段归类，
    # 配合 PERSISTENT_CARD_PREFIXES 里的 "btd6cx" 进入 256MB 持久池——
    # 波次快照是静态数据，不能放 64MB 普通池（按 mtime 驱逐，长期必被挤掉）
    "waves_click": {
        "title": "点击波次",
        "image": ("DefaultRoundSet", "btd6cx_def", "普通回合组 DefaultRoundSet"),
    },
    "waves_alt": {
        "title": "替代波次",
        "image": ("AlternateRoundSet", "btd6cx_abr", "替代气球回合（ABR）AlternateRoundSet"),
    },
}

_SESSION_TTL = 120      # 菜单会话空闲过期（秒）
_NAV_COOLDOWN = 2.0     # 菜单内数字回复的最小间隔（秒/人），静默丢弃
_QUIT_WORDS = {"0"}  # 回复 0 退出
_FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")  # 全角→半角

# 会话：key "群号或0:用户QQ" → {"node": 当前菜单节点 id, "ts": 最近交互时间}；纯内存
_sessions: dict[str, dict] = {}
_nav_ts: dict[str, float] = {}


def _skey(event: MessageEvent) -> str:
    group_id = getattr(event, "group_id", None)
    user_id = str(getattr(event, "user_id", "0") or "0")
    return f"{group_id or 0}:{user_id}"


def _get_session(event: MessageEvent) -> dict | None:
    key = _skey(event)
    s = _sessions.get(key)
    if not s or time.time() - s["ts"] > _SESSION_TTL:
        _sessions.pop(key, None)
        return None
    return s


def _set_session(event: MessageEvent, node: str) -> None:
    _sessions[_skey(event)] = {"node": node, "ts": time.time()}


def _drop_session(event: MessageEvent) -> None:
    _sessions.pop(_skey(event), None)


async def _has_active_session(event: MessageEvent) -> bool:
    """数字回复 matcher 的门卫：仅当该用户/群有未过期菜单会话才放行，
    对无会话用户的纯数字消息（正常聊天、其他插件）完全透明零影响。"""
    return _get_session(event) is not None


def _menu_text(node_id: str) -> str:
    node = MENU_TREE[node_id]
    lines = [f"🔍 {node['title']}"]
    children = node.get("children") or {}
    for num in sorted(children, key=int):
        lines.append(f"{num}. {MENU_TREE[children[num]]['title']}")
    lines.append("────────────")
    lines.append("回复编号选择，回复 0 退出")
    return "\n".join(lines)


# ---------------- 波次长图渲染 ----------------

# 基础气球无图标素材，用 CSS 色点（配色对齐游戏）；MOAB 系/陶瓷走既有 ui 图标
_BLOON_DOT_CSS = {
    "红气球": "#e23d3d", "蓝气球": "#4aa3e8", "绿气球": "#57b94e",
    "黄气球": "#f2d33c", "粉气球": "#f28cc2", "白气球": "#f5f5f5",
    "黑气球": "#333333", "紫气球": "#9b59d0", "铅气球": "#8a8f98",
    "斑马气球": "linear-gradient(90deg,#2b2b2b 0 50%,#efefef 50% 100%)",
    "彩虹气球": "linear-gradient(180deg,#e23d3d,#f2d33c 55%,#57b94e,#4aa3e8)",
}


def _fmt_income(v) -> str:
    try:
        n = float(v)
    except (TypeError, ValueError):
        return "-"
    return f"{n / 1000:.1f}k" if n >= 10000 else f"{n:.0f}"


def _groups_chips_html(groups: list) -> str:
    """bloonGroups → 气球 chips：MOAB 系/陶瓷用本地图标，基础气球用 CSS 色点，
    属性（加固/再生/隐形）为文字角标；同名合并、保持出现顺序（与 _group_summary 一致）。"""
    order: list[tuple[str, tuple[str, ...]]] = []
    counts: dict[tuple[str, tuple[str, ...]], int] = {}
    for g in groups or []:
        base, traits = roundsets._parse_bloon(g.get("bloon"))
        key = (base, traits)
        if key not in counts:
            order.append(key)
            counts[key] = 0
        try:
            counts[key] += int(g.get("count") or 0)
        except (TypeError, ValueError):
            pass
    chips = []
    for base, traits in order:
        n = counts[(base, traits)]
        icon_file = cards_mod.rules._ROUND_BLOON_ICON_FILES.get(base, "")
        url = assets._ui_asset_data_url(icon_file) if icon_file else ""
        full_name = "".join(traits) + base if traits else base
        title = util._esc(full_name)
        if url:
            visual = f"<img class='qx-bicon' src='{util._esc(url)}' alt='{title}' title='{title}'/>"
        else:
            color = _BLOON_DOT_CSS.get(base, "#9aa5b1")
            visual = f"<span class='qx-bdot' style='background:{color}' title='{title}'></span>"
        trait_html = "".join(f"<span class='qx-btrait'>{util._esc(t)}</span>" for t in traits)
        count_html = f"<span class='qx-bcount'>×{n}</span>" if n != 1 else ""
        chips.append(
            "<span class='qx-bchip'>" + visual
            + f"<span class='qx-bname'>{util._esc(base)}{trait_html}</span>"
            + count_html + "</span>"
        )
    return "".join(chips)


def _estimate_card_height(rounds: list) -> int:
    """按行数与每行 chips 估算画布高度。

    pdftoppm -singlefile 只出第一页：@page 高度必须给足，宁可余量不可截断。"""
    head = 170            # 标题 + 副标题 + 首个面板边距
    row_h = 34            # 单行基准
    extra_line = 26       # chips 换行的额外行高
    usable = 560          # 组成列可用宽度（CARD_W 减卡片/面板内边距与数字列后约值）
    body = 0.0
    for r in rounds:
        est_w = len(r.get("bloonGroups") or []) * 108
        lines = max(1, -(-est_w // usable))
        body += row_h + (lines - 1) * extra_line
    secs = max(1, -(-len(rounds) // 20))
    total = head + body + secs * 46 + 80
    return int(total * 1.05) + 40


def _roundset_html(set_name: str, title: str, subtitle: str) -> str:
    """回合组快照 → 波次长图 HTML（_shell 外壳，每 20 回合一个面板）。"""
    data = roundsets.load_set(set_name) or {}
    rounds = [r for r in data.get("rounds") or [] if isinstance(r.get("roundNumber"), int)]
    rounds.sort(key=lambda r: r["roundNumber"])
    if not rounds:
        raise ValueError(f"roundset 快照为空: {set_name}")

    parts: list[str] = []
    in_panel = False
    for idx, r in enumerate(rounds):
        if idx % 20 == 0:
            if in_panel:
                parts.append("</tbody></table></div>")
            in_panel = True
            lo, hi = idx + 1, min(idx + 20, len(rounds))
            parts.append(
                "<div class='panel'><div class='qx-sec'>"
                f"第 {lo}–{hi} 回合</div>"
                "<table class='qx-tab'><thead><tr>"
                "<th class='c-num'>回合</th><th>气球组成</th>"
                "<th class='c-rbe'>RBE</th><th class='c-inc'>本波收入</th>"
                "</tr></thead><tbody>"
            )
        parts.append(
            "<tr>"
            f"<td class='c-num'>{r['roundNumber']}</td>"
            f"<td class='c-comp'>{_groups_chips_html(r.get('bloonGroups') or [])}</td>"
            f"<td class='c-rbe'>{util._num0(r.get('rbe'))}</td>"
            f"<td class='c-inc'>{_fmt_income(r.get('income'))}</td>"
            "</tr>"
        )
    if in_panel:
        parts.append("</tbody></table></div>")

    body = (
        "<style>"
        ".qx-title { font-size: 30px; font-weight: 700; padding: 4px 0 2px; }"
        ".qx-sub { font-size: 15px; color: #cfe6ff; padding-bottom: 2px; }"
        ".qx-sec { font-size: 19px; font-weight: 700; color: #ffe566; padding: 2px 0 6px; }"
        ".qx-tab { width: 100%; border-collapse: collapse; }"
        ".qx-tab th { font-size: 13px; color: #8fd0f0; text-align: left;"
        " padding: 2px 4px 4px; border-bottom: 1px solid #2f4a6d; }"
        ".qx-tab td { font-size: 13px; padding: 5px 4px;"
        " border-bottom: 1px solid rgba(255,255,255,.07); vertical-align: middle; }"
        ".c-num { width: 58px; font-family: 'Luckiest Guy', Arial, sans-serif;"
        " font-size: 16px; color: #38e1ff; }"
        ".c-rbe { width: 60px; text-align: right; color: #cfe6ff; }"
        ".c-inc { width: 88px; text-align: right; color: #ffe566; }"
        "th.c-rbe, th.c-inc { text-align: right; }"
        ".qx-bchip { display: inline-block; white-space: nowrap; margin: 1px 10px 1px 0; }"
        ".qx-bicon { width: 22px; height: 22px; vertical-align: middle; }"
        ".qx-bdot { display: inline-block; width: 17px; height: 17px; border-radius: 50%;"
        " border: 1.5px solid rgba(0,0,0,.55); vertical-align: middle;"
        " box-shadow: inset -2px -3px 0 rgba(0,0,0,.22), inset 2px 2px 0 rgba(255,255,255,.35); }"
        ".qx-bname { font-size: 13px; color: #eaf4ff; vertical-align: middle; }"
        ".qx-btrait { display: inline-block; font-size: 10px; color: #ffc2e8;"
        " background: rgba(0,0,0,.35); border-radius: 4px; padding: 0 3px;"
        " margin-left: 3px; vertical-align: middle; }"
        ".qx-bcount { display: inline-block; font-size: 12px; font-weight: 700;"
        " color: #ffffff; margin-left: 2px; vertical-align: middle; }"
        "</style>"
        "<div class='card'>"
        f"<div class='qx-title'>气球波次 · {util._esc(title)}</div>"
        f"<div class='qx-sub'>{util._esc(subtitle)} ｜ 共 {len(rounds)} 个回合</div>"
        + "".join(parts)
        + "</div>"
    )
    return cards_mod._shell(body, _estimate_card_height(rounds))


def _roundset_text(set_name: str, title: str, subtitle: str) -> str:
    """渲染失败时的纯文本回退（前 40 回合摘要，避免消息超长）。"""
    data = roundsets.load_set(set_name) or {}
    rounds = [r for r in data.get("rounds") or [] if isinstance(r.get("roundNumber"), int)]
    rounds.sort(key=lambda r: r["roundNumber"])
    if not rounds:
        return f"⚠️ {title}：本地波次数据缺失（{set_name}）"
    lines = [f"{title}（{subtitle}）", "⚠️ 图片渲染失败，以下为前 40 回合文本摘要", ""]
    for r in rounds[:40]:
        lines.append(f"第{r['roundNumber']}回合：{roundsets._group_summary(r.get('bloonGroups') or [])}")
    if len(rounds) > 40:
        lines.append(f"……另有 {len(rounds) - 40} 个回合，略")
    return "\n".join(lines)


# ---------------- matcher 与会话处理 ----------------

cx_cmd = on_command("cx", priority=5, block=True)
cx_nav_cmd = on_regex(r"^\s*\d{1,2}\s*$", rule=_has_active_session,
                      priority=3, block=True)


@cx_cmd.handle()
async def handle_cx(event: MessageEvent):
    await nkapi._enforce_cooldown(cx_cmd, event, "cx")
    _set_session(event, "root")
    await cx_cmd.finish(_menu_text("root"))


@cx_nav_cmd.handle()
async def handle_cx_nav(event: MessageEvent):
    sess = _get_session(event)
    if not sess:
        return
    # 全角数字归一化：Python re 的 \d 默认匹配 Unicode 全角数字（２），
    # 先转半角再匹配菜单编号，避免手机全角输入落到无效编号
    text = event.get_plaintext().strip().lower().translate(_FULLWIDTH_DIGITS)
    if text in _QUIT_WORDS:
        _drop_session(event)
        await cx_nav_cmd.finish("已退出查询菜单，需要时再发 .cx")
    # 导航轻冷却：过快连点静默丢弃（不动 nkapi 冷却表，避免误弹"请求太频繁"）
    # 记录在无效编号判断之前：无效编号提示同样计入冷却，防止连发刷屏
    key = _skey(event)
    now = time.time()
    if now - _nav_ts.get(key, 0.0) < _NAV_COOLDOWN:
        return
    _nav_ts[key] = now
    node = MENU_TREE.get(sess["node"]) or {}
    children = node.get("children") or {}
    child_id = children.get(text)
    if child_id is None:
        await cx_nav_cmd.finish(f"⚠️ 无效编号「{text}」，请回复菜单中的编号，回复 0 退出")

    child = MENU_TREE[child_id]
    if "children" in child:
        _set_session(event, child_id)
        await cx_nav_cmd.finish(_menu_text(child_id))
    # 图片叶子 = 终态：会话随即结束，长图命中缓存则秒发
    _drop_session(event)
    set_name, prefix, subtitle = child["image"]
    title = child["title"]
    try:
        path = await cards_mod._render_card(
            prefix, lambda s=set_name, t=title, d=subtitle: _roundset_html(s, t, d)
        )
    except Exception:
        _logger.warning("BTD6 查询长图渲染失败，回退文本 prefix=%s", prefix, exc_info=True)
        await cx_nav_cmd.finish(_roundset_text(set_name, title, subtitle))
    await cx_nav_cmd.finish(MessageSegment.image(Path(path).as_uri()))


# ---------------- 启动预热 ----------------

def _image_leaves() -> list[tuple[str, str, str, str]]:
    """MENU_TREE 全部图片叶子 → [(title, set_name, prefix, subtitle), ...]"""
    out = []
    for node in MENU_TREE.values():
        if "image" in node:
            set_name, prefix, subtitle = node["image"]
            out.append((node["title"], set_name, prefix, subtitle))
    return out


# 事件循环只持 task 弱引用：预热任务必须保存模块级强引用，否则 sleep 挂起期间被 GC 静默吞掉
_prewarm_task: asyncio.Task | None = None


async def _prewarm_job() -> None:
    # 连接后 15 秒即预渲染（错开 push.py 的 5 秒启动预热高峰），全部资料落盘后查询零渲染
    await asyncio.sleep(15)
    for title, set_name, prefix, subtitle in _image_leaves():
        try:
            await cards_mod._render_card(
                prefix, lambda s=set_name, t=title, d=subtitle: _roundset_html(s, t, d)
            )
            _logger.info("BTD6 查询菜单长图预热完成: %s", set_name)
        except Exception:
            _logger.warning("BTD6 查询菜单长图预热失败: %s", set_name, exc_info=True)


# 优先 on_bot_connect（与 push.py 等插件一致的预热时机）；旧环境无该钩子回退 on_startup。
# on_bot_connect 会传入 Bot 实例，on_startup 不传参：bot 默认 None 兼容两种钩子。
_register_warmup = getattr(get_driver(), "on_bot_connect", get_driver().on_startup)


@_register_warmup
async def _start_prewarm(bot: object | None = None) -> None:
    """机器人连接后立即后台预渲染全部菜单资料到本地（数据/版式不变则只渲染一次）。"""
    global _prewarm_task
    if _prewarm_task and not _prewarm_task.done():
        return  # 断线重连防重入：预热已在跑或已完成
    _prewarm_task = asyncio.create_task(_prewarm_job())
