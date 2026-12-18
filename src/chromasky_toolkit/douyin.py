# src/chromasky_toolkit/douyin.py
"""
抖音图文素材生成器。

职责：为「日期 + 事件」生成一套可直接上传抖音图文的素材包：
    outputs/douyin/{YYYY-MM-DD}_{sunrise|sunset}/
        01_cover.png    封面卡（标题 + 最高指数 + Top3 城市预览）
        02_map.png      地图卡（综合指数图居中嵌入 3:4 画布）
        03_cities.png   城市榜卡（最佳观赏城市排名，无上榜城市时跳过）
        caption.txt     自动生成的发布文案（含话题标签）

数据来源与复用：
- 事件选择复用 gallery 的事件对象与 Hero 选择（live -> upcoming -> latest）；
- 指数网格读取 outputs/calculations/{date}/glow_index_result_{HHMM}.nc，
  窗口内逐格取最大，与 mapping.py 的综合图合成逻辑一致；
- 城市坐标来自 map_data/china_cities.csv（列 lon/lat/name/name_en）。

本模块不依赖 FastAPI/模板，便于单元测试与命令行复用。
"""

import logging
import math
from datetime import date as date_cls
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import pandas as pd
import xarray as xr
from PIL import Image, ImageDraw, ImageFont

from . import config, gallery

logger = logging.getLogger("ChromaSkyDouyin")

# --- 常量 ---

# 素材包内的固定文件名（scan_packages 依据 01_/02_/03_ 前缀排序展示）
COVER_FILENAME = "01_cover.png"
MAP_FILENAME = "02_map.png"
CITIES_FILENAME = "03_cities.png"
CAPTION_FILENAME = "caption.txt"

# 日出/日落对应的文案词与 emoji（sunset=晚霞/朝霞 之外的统称不用）
_EVENT_GLOW_NAME: dict[str, str] = {"sunrise": "朝霞", "sunset": "晚霞"}
_EVENT_GLOW_EMOJI: dict[str, str] = {"sunrise": "🌅", "sunset": "🌇"}
_EVENT_HASHTAGS: dict[str, str] = {
    "sunrise": "#朝霞 #日出",
    "sunset": "#晚霞 #日落",
}
# 公共话题标签，拼接在各事件专属标签之后
_BASE_HASHTAGS = "#火烧云 #天空 #天气预报"

# 视觉常量：暗色主题与 config 的设计色保持一致（深墨蓝底 + 暖色强调）
_INK_TOP = (8, 9, 15)        # 渐变顶部（近 #08090f）
_INK_BOTTOM = (46, 22, 14)   # 渐变底部（暖余烬色）
_TRACK_COLOR = (30, 32, 42)  # 城市榜分数条轨道底色
_TEXT_MAIN = (243, 238, 230)  # 暖白主文字（对应 Web 端 --text-1）
_TEXT_DIM = (150, 152, 164)   # 次级文字
_BRAND_TEXT = "CHROMA SKY · 火烧云指数"

# 指数分数 -> 颜色：复用 config 的 CHROMA_SKY 五色带及其节点
_SCORE_NODES: tuple[float, ...] = tuple(config.CHROMA_SKY_COLOR_NODES)
_SCORE_PALETTE: tuple[tuple[int, int, int], ...] = tuple(
    tuple(int(color[i : i + 2], 16) for i in (1, 3, 5))  # "#rrggbb" -> (r, g, b)
    for color in config.CHROMA_SKY_COLORS
)

# 字体缓存：同字号只加载一次
_FONT_CACHE: dict[int, ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}
_font_warned = False


# --- 字体与基础绘图工具 ---


def _display_path(path: Path) -> Path | str:
    """日志用路径展示：优先相对项目根；无法相对化（如符号链接的 outputs）时回退绝对路径。"""
    try:
        return path.relative_to(config.LOG_BASE_PATH)
    except ValueError:
        return path


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """按字号加载霞鹜文楷字体（带缓存）；缺失时告警一次并回退默认字体。"""
    global _font_warned
    cached = _FONT_CACHE.get(size)
    if cached is not None:
        return cached
    font_path = config.FONT_DIR / config.MAP_FONT_FILENAME
    try:
        font: ImageFont.FreeTypeFont | ImageFont.ImageFont = ImageFont.truetype(
            str(font_path), size=size
        )
    except (OSError, ValueError):
        if not _font_warned:
            logger.warning(
                "中文字体缺失（%s），素材图文字将退化为默认字体（中文可能显示为方块）。",
                font_path,
            )
            _font_warned = True
        font = ImageFont.load_default()
    _FONT_CACHE[size] = font
    return font


def _lerp_color(
    start: tuple[int, int, int], end: tuple[int, int, int], t: float
) -> tuple[int, int, int]:
    """在两个 RGB 颜色之间线性插值，t=0 返回 start，t=1 返回 end。"""
    clamped = max(0.0, min(1.0, t))
    return tuple(
        round(s + (e - s) * clamped) for s, e in zip(start, end)
    )  # type: ignore[return-value]


def _score_color(score: float) -> tuple[int, int, int]:
    """按指数分值在 CHROMA_SKY 色带上插值出强调色（蓝->黄->橙->红->粉）。"""
    clamped = max(0.0, min(1.0, score))
    for i in range(len(_SCORE_NODES) - 1):
        left, right = _SCORE_NODES[i], _SCORE_NODES[i + 1]
        if clamped <= right:
            span = right - left
            t = 0.0 if span <= 0 else (clamped - left) / span
            return _lerp_color(_SCORE_PALETTE[i], _SCORE_PALETTE[i + 1], t)
    return _SCORE_PALETTE[-1]


def _vertical_gradient(size: tuple[int, int]) -> Image.Image:
    """生成自上而下的暗色渐变底图（顶部深墨蓝 -> 底部暖余烬色）。"""
    width, height = size
    img = Image.new("RGB", size)
    draw = ImageDraw.Draw(img)
    for y in range(height):
        color = _lerp_color(_INK_TOP, _INK_BOTTOM, y / max(1, height - 1))
        draw.line([(0, y), (width, y)], fill=color)
    return img


def _fit_text_font(
    draw: ImageDraw.ImageDraw, text: str, max_width: int, base_size: int
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """选择不超过 max_width 的最大字号（从 base_size 逐步缩小，防止长文本溢出画布）。"""
    size = base_size
    while size > 12:
        font = _load_font(size)
        if draw.textlength(text, font=font) <= max_width:
            return font
        size = max(12, int(size * 0.92))
    return _load_font(12)


def _fit_image_contain(
    img: Image.Image, box: tuple[int, int, int, int]
) -> tuple[Image.Image, tuple[int, int]]:
    """把图片等比缩放到能放进 box（contain），返回 (缩放后图片, 粘贴左上角坐标)。"""
    box_left, box_top, box_right, box_bottom = box
    box_w, box_h = box_right - box_left, box_bottom - box_top
    scale = min(box_w / img.width, box_h / img.height)
    new_size = (max(1, round(img.width * scale)), max(1, round(img.height * scale)))
    resized = img.resize(new_size, Image.LANCZOS)
    paste_xy = (
        box_left + (box_w - new_size[0]) // 2,
        box_top + (box_h - new_size[1]) // 2,
    )
    return resized, paste_xy


def _paste_image(canvas: Image.Image, img: Image.Image, xy: tuple[int, int]) -> None:
    """把图片粘贴到画布，透明通道（RGBA/LA）正确合成。"""
    if img.mode in ("RGBA", "LA"):
        canvas.paste(img, xy, img)
    else:
        canvas.paste(img, xy)


# --- 数据获取 ---


def select_target_event(
    now: datetime | None = None,
    date: str | None = None,
    event: Literal["sunrise", "sunset"] | None = None,
) -> dict[str, Any] | None:
    """
    选择要生成素材包的目标事件（gallery 事件对象）。

    - date + event 同时给定时：精确匹配该存档，找不到返回 None；
    - 缺省时复用 gallery.select_hero 的顺序：live -> upcoming -> latest；
    - date / event 只给其一视为无效参数，返回 None。
    """
    if (date is None) != (event is None):
        logger.error("参数无效：date 与 event 必须同时提供（或同时省略）。")
        return None
    if event not in (None, "sunrise", "sunset"):
        logger.error("参数无效：event 只能是 'sunrise' 或 'sunset'，收到 %r。", event)
        return None

    current = gallery.now_local() if now is None else now
    events = gallery.scan_event_maps(now=current)

    if date is not None and event is not None:
        key = f"{date}_{event}"
        for candidate in events:
            if candidate["key"] == key:
                return candidate
        logger.warning("未找到 %s 的存档综合图，无法生成素材包。", key)
        return None

    hero, hero_kind, _notice = gallery.select_hero(events, now=current)
    if hero is None:
        logger.warning("当前无任何存档综合图，无法生成素材包。")
        return None
    logger.info("已选择目标事件: %s（hero=%s）。", hero["key"], hero_kind)
    return hero


def load_score_grid(date_str: str, event: Literal["sunrise", "sunset"]) -> xr.DataArray | None:
    """
    读取指定日期、事件窗口内所有时间点的 final_score，逐格取最大。

    与 mapping.run_drawing 的综合图合成逻辑一致：
    - 时间点列表来自 config.event_times_for_date（按目标日期月份选季节）；
    - 跳过缺失文件与全零占位结果；
    - 无任何可用数据时返回 None。
    """
    times = config.event_times_for_date(date_str, event)
    arrays: list[xr.DataArray] = []
    for hhmm in times:
        time_str = hhmm.replace(":", "")
        result_path = config.CALCULATION_OUTPUTS_DIR / date_str / f"glow_index_result_{time_str}.nc"
        if not result_path.exists():
            continue
        try:
            with xr.open_dataset(result_path) as results_ds:
                if "final_score" not in results_ds:
                    continue
                grid = results_ds["final_score"].load()
        except Exception as exc:
            logger.warning("读取计算结果失败 %s: %s", result_path.name, exc)
            continue
        if float(grid.max()) == 0:
            # 计算阶段写入的全零占位（该时段无日出/日落活动点），不参与合成
            continue
        arrays.append(grid)

    if not arrays:
        logger.info("日期 %s 事件 %s 无可用指数数据，素材包将降级生成。", date_str, event)
        return None
    if len(arrays) == 1:
        return arrays[0]
    # coords='minimal' + compat='override'：丢弃各时段间取值不同的 GFS step 坐标
    return xr.concat(arrays, dim="time", coords="minimal", compat="override").max(dim="time")


def rank_cities(
    score_grid: xr.DataArray | None,
    top_n: int | None = None,
    min_score: float | None = None,
) -> list[dict[str, Any]]:
    """
    按指数分值对城市排名，返回 [{name, name_en, lat, lon, score}, ...]。

    - 采样方式与 /api/glow-index 一致（xarray 线性插值）；
    - NaN 与低于 min_score（默认 config.DOUYIN_MIN_CITY_SCORE）的城市不上榜；
    - 城市文件缺失或 score_grid 为 None 时返回空列表。
    """
    if score_grid is None:
        return []
    n = config.DOUYIN_TOP_CITY_COUNT if top_n is None else top_n
    threshold = config.DOUYIN_MIN_CITY_SCORE if min_score is None else min_score

    if not config.CITIES_CSV_PATH.exists():
        logger.warning("城市数据文件缺失（%s），城市榜将留空。", config.CITIES_CSV_PATH)
        return []

    try:
        df_cities = pd.read_csv(config.CITIES_CSV_PATH)
    except Exception as exc:
        logger.warning("读取城市数据失败 %s: %s", config.CITIES_CSV_PATH, exc)
        return []

    ranked: list[dict[str, Any]] = []
    for _, city in df_cities.iterrows():
        try:
            score = float(
                score_grid.interp(
                    latitude=float(city["lat"]), longitude=float(city["lon"])
                ).item()
            )
        except (ValueError, TypeError, KeyError):
            continue
        if not math.isfinite(score) or score < threshold:
            continue
        name = str(city.get("name") or "").strip()
        name_en = str(city.get("name_en") or "").strip()
        ranked.append(
            {
                "name": name or name_en,
                "name_en": name_en or name,
                "lat": float(city["lat"]),
                "lon": float(city["lon"]),
                "score": round(score, 2),
            }
        )

    ranked.sort(key=lambda item: item["score"], reverse=True)
    return ranked[:n]


# --- 文案生成 ---


def build_caption(
    event: dict[str, Any],
    cities: list[dict[str, Any]],
    top_score: float | None,
    min_score: float | None = None,
) -> str:
    """
    生成简洁数据流风格的发布文案（纯文本，含话题标签）。

    - 有城市上榜：列出前 3 城市与分值；
    - 有数据但全部低于阈值：改为「观赏条件一般」措辞；
    - 无指数数据：降级为不含分值的通用文案。
    """
    event_type = event["event"]
    glow_name = _EVENT_GLOW_NAME.get(event_type, "火烧云")
    emoji = _EVENT_GLOW_EMOJI.get(event_type, "✨")
    hashtags = f"{_EVENT_HASHTAGS.get(event_type, '')} {_BASE_HASHTAGS}".strip()
    threshold = config.DOUYIN_MIN_CITY_SCORE if min_score is None else min_score

    lines: list[str] = []
    if cities:
        lines.append(f"{glow_name}指数预报来啦{emoji}")
        top_preview = " / ".join(f"{c['name']} {c['score']:.2f}" for c in cities[:3])
        lines.append(f"最值得关注：{top_preview}")
    elif top_score is not None:
        lines.append(f"{glow_name}指数偏低{emoji}")
        lines.append("全域观赏条件一般，大概率看不到漫天红霞，别跑空啦")
    else:
        lines.append(f"{glow_name}指数预报{emoji}")

    lines.append(f"{event['date_label_full']} · 观赏时段 {event['window_text']}")
    lines.append("指数越高，出现漫天红霞的概率越大")
    lines.append(hashtags)
    return "\n".join(lines) + "\n"


# --- 图像合成 ---


def _compose_cover(
    event: dict[str, Any],
    cities: list[dict[str, Any]],
    top_score: float | None,
) -> Image.Image:
    """
    封面卡：暗色渐变底 + 大标题 + 日期/时段 + 最高指数徽章 + Top3 城市预览。
    """
    width, height = config.DOUYIN_IMAGE_WIDTH, config.DOUYIN_IMAGE_HEIGHT
    canvas = _vertical_gradient((width, height))
    draw = ImageDraw.Draw(canvas)
    event_type = event["event"]
    glow_name = _EVENT_GLOW_NAME.get(event_type, "火烧云")

    # 顶部 kicker：品牌小字
    kicker_font = _load_font(40)
    draw.text((width / 2, 130), _BRAND_TEXT, font=kicker_font, fill=_TEXT_DIM, anchor="mm")

    # 主标题：晚霞预报 / 朝霞预报（自适应缩放防溢出）
    title = f"{glow_name}预报"
    title_font = _fit_text_font(draw, title, int(width * 0.8), 170)
    draw.text((width / 2, 330), title, font=title_font, fill=_TEXT_MAIN, anchor="mm")

    # 日期与观赏时段
    date_font = _load_font(48)
    draw.text(
        (width / 2, 540), event["date_label_full"], font=date_font, fill=_TEXT_MAIN, anchor="mm"
    )
    window_font = _load_font(42)
    draw.text(
        (width / 2, 625),
        f"观赏时段 {event['window_text']}",
        font=window_font,
        fill=_TEXT_DIM,
        anchor="mm",
    )

    # 最高指数徽章（无数据时跳过）
    if top_score is not None:
        score = round(float(top_score), 2)
        accent = _score_color(score)
        pill_box = (width / 2 - 220, 760, width / 2 + 220, 1030)
        draw.rounded_rectangle(pill_box, radius=60, fill=(16, 18, 26))
        draw.text((width / 2, 850), f"{score:.2f}", font=_load_font(150), fill=accent, anchor="mm")
        draw.text((width / 2, 975), "最高指数", font=_load_font(40), fill=_TEXT_DIM, anchor="mm")

    # Top3 城市预览（有上榜城市时）
    if cities:
        preview = " · ".join(f"{c['name']} {c['score']:.2f}" for c in cities[:3])
        preview_font = _fit_text_font(draw, preview, int(width * 0.86), 46)
        draw.text((width / 2, 1170), preview, font=preview_font, fill=_TEXT_MAIN, anchor="mm")

    # 底部说明
    note_font = _load_font(36)
    draw.text((width / 2, 1340), "指数越高 · 红霞概率越大", font=note_font, fill=_TEXT_DIM, anchor="mm")
    return canvas


def _resolve_map_source(event: dict[str, Any]) -> Path | None:
    """定位事件的综合图源文件：优先 PNG（原始质量），缺失时回退 WebP。"""
    png_path = config.MAP_OUTPUTS_DIR / "composite" / f"glow_index_composite_{event['key']}.png"
    if png_path.exists():
        return png_path
    webp_path = (
        config.MAP_WEBP_OUTPUTS_DIR / "composite" / f"glow_index_composite_{event['key']}.webp"
    )
    if webp_path.exists():
        return webp_path
    return None


def _compose_map_card(event: dict[str, Any], map_source: Path) -> Image.Image:
    """地图卡：3:4 画布顶部标题条 + 综合图等比居中 + 底部品牌条。"""
    width, height = config.DOUYIN_IMAGE_WIDTH, config.DOUYIN_IMAGE_HEIGHT
    canvas = _vertical_gradient((width, height))
    draw = ImageDraw.Draw(canvas)

    # 顶部标题（两行：完整日期 + 事件与时段）
    title_font = _fit_text_font(draw, event["date_label_full"], int(width * 0.85), 56)
    draw.text((width / 2, 110), event["date_label_full"], font=title_font, fill=_TEXT_MAIN, anchor="mm")
    subtitle = f"{event['event_label']}火烧云指数 · {event['window_text']}"
    subtitle_font = _fit_text_font(draw, subtitle, int(width * 0.85), 44)
    draw.text((width / 2, 195), subtitle, font=subtitle_font, fill=_TEXT_DIM, anchor="mm")

    # 综合图等比居中嵌入中部区域
    map_img = Image.open(map_source)
    fitted, paste_xy = _fit_image_contain(map_img, (40, 260, width - 40, height - 180))
    _paste_image(canvas, fitted, paste_xy)
    map_img.close()

    # 底部品牌条
    brand_font = _load_font(36)
    draw.text((width / 2, height - 80), _BRAND_TEXT, font=brand_font, fill=_TEXT_DIM, anchor="mm")
    return canvas


def _compose_city_card(
    event: dict[str, Any], cities: list[dict[str, Any]]
) -> Image.Image:
    """城市榜卡：排名列表 + 按分值着色的分数条。"""
    width, height = config.DOUYIN_IMAGE_WIDTH, config.DOUYIN_IMAGE_HEIGHT
    canvas = _vertical_gradient((width, height))
    draw = ImageDraw.Draw(canvas)
    glow_name = _EVENT_GLOW_NAME.get(event["event"], "火烧云")

    title_font = _load_font(76)
    draw.text((width / 2, 170), "最佳观赏城市榜", font=title_font, fill=_TEXT_MAIN, anchor="mm")
    subtitle = f"{event['day_label']}{event['event_label']} · {glow_name}指数 TOP{len(cities)}"
    subtitle_font = _fit_text_font(draw, subtitle, int(width * 0.85), 44)
    draw.text((width / 2, 265), subtitle, font=subtitle_font, fill=_TEXT_DIM, anchor="mm")

    # 每行一个城市：排名圆徽 + 城市名 + 分数 + 分数条
    # 布局：名称/分数行高 76，圆徽半径 36（底边 top+74），分数条从 top+92 起，
    # 两者留 18px 间距，避免圆徽与条粘连
    row_top = 380
    row_height = 165
    bar_left, bar_right = 120, width - 120
    for index, city in enumerate(cities):
        top = row_top + index * row_height
        accent = _score_color(city["score"])

        # 排名圆徽
        badge_radius = 36
        badge_center = (156, top + 38)
        draw.ellipse(
            (
                badge_center[0] - badge_radius,
                badge_center[1] - badge_radius,
                badge_center[0] + badge_radius,
                badge_center[1] + badge_radius,
            ),
            fill=accent,
        )
        rank_font = _load_font(38)
        draw.text(badge_center, str(index + 1), font=rank_font, fill=(10, 10, 14), anchor="mm")

        # 城市名与分数
        name_font = _fit_text_font(draw, city["name"], 420, 52)
        draw.text((250, top + 38), city["name"], font=name_font, fill=_TEXT_MAIN, anchor="lm")
        score_font = _load_font(56)
        draw.text((bar_right, top + 34), f"{city['score']:.2f}", font=score_font, fill=accent, anchor="rm")

        # 分数条：轨道 + 按分值比例的填充
        bar_top = top + 92
        draw.rounded_rectangle(
            (bar_left, bar_top, bar_right, bar_top + 22), radius=11, fill=_TRACK_COLOR
        )
        fill_width = max(24, round((bar_right - bar_left) * max(0.0, min(1.0, city["score"]))))
        draw.rounded_rectangle(
            (bar_left, bar_top, bar_left + fill_width, bar_top + 22), radius=11, fill=accent
        )

    brand_font = _load_font(36)
    draw.text((width / 2, height - 80), _BRAND_TEXT, font=brand_font, fill=_TEXT_DIM, anchor="mm")
    return canvas


# --- 素材包构建与扫描 ---


def build_package(
    target_event: dict[str, Any],
    score_grid: xr.DataArray | None = None,
    cities: list[dict[str, Any]] | None = None,
    top_score: float | None = None,
    output_dir: Path | None = None,
) -> Path:
    """
    为目标事件生成完整素材包，返回包目录路径。

    - 目录幂等覆盖（重复生成直接重写同名文件）；
    - 城市榜缺数据/无上榜城市时跳过 03_cities.png；
    - 综合图源文件缺失时抛 FileNotFoundError（上游 run_generation 捕获记日志）。
    """
    key = target_event["key"]
    package_dir = (output_dir or config.DOUYIN_OUTPUTS_DIR) / key
    package_dir.mkdir(parents=True, exist_ok=True)

    map_source = _resolve_map_source(target_event)
    if map_source is None:
        raise FileNotFoundError(f"未找到 {key} 的综合图存档，无法生成素材包。")

    cities = cities if cities is not None else []

    logger.info(f"开始生成抖音素材包: {key} -> {_display_path(package_dir)}")

    # 1. 封面卡
    cover = _compose_cover(target_event, cities, top_score)
    cover.save(package_dir / COVER_FILENAME, "PNG")
    cover.close()

    # 2. 地图卡
    map_card = _compose_map_card(target_event, map_source)
    map_card.save(package_dir / MAP_FILENAME, "PNG")
    map_card.close()

    # 3. 城市榜卡（仅在有上榜城市时生成）
    if cities:
        city_card = _compose_city_card(target_event, cities)
        city_card.save(package_dir / CITIES_FILENAME, "PNG")
        city_card.close()

    # 4. 发布文案
    caption = build_caption(target_event, cities, top_score)
    (package_dir / CAPTION_FILENAME).write_text(caption, encoding="utf-8")

    logger.info(f"✅ 抖音素材包已生成: {_display_path(package_dir)}")
    return package_dir


def scan_packages(
    now: datetime | None = None, packages_dir: Path | None = None
) -> list[dict[str, Any]]:
    """
    扫描 outputs/douyin/ 下的素材包目录，返回按日期降序的素材包对象列表。

    目录需形如 {YYYY-MM-DD}_{sunrise|sunset} 且包含 caption.txt 才算有效包；
    非法目录名/日期跳过并记日志，不抛异常。路径与 now 均可注入便于测试。
    """
    current = gallery.now_local() if now is None else gallery._resolve_now(now)
    root = packages_dir if packages_dir is not None else config.DOUYIN_OUTPUTS_DIR
    packages: list[dict[str, Any]] = []
    if not root.exists() or not root.is_dir():
        return packages

    for package_dir in sorted(root.iterdir(), key=lambda p: p.name, reverse=True):
        if not package_dir.is_dir():
            continue
        caption_path = package_dir / CAPTION_FILENAME
        if not caption_path.is_file():
            logger.debug("忽略缺少 caption.txt 的素材目录: %s", package_dir.name)
            continue
        key_parts = package_dir.name.rsplit("_", 1)
        if len(key_parts) != 2:
            continue
        date_str, event = key_parts[0], key_parts[1]
        if event not in gallery.EVENT_LABELS:
            continue
        try:
            parsed_date = date_cls.fromisoformat(date_str)
        except ValueError:
            logger.warning("跳过非法日期的素材包目录: %s", package_dir.name)
            continue

        image_files = sorted(
            p for p in package_dir.glob("*.png") if p.is_file()
        )
        # 生成时间取包内最新文件的 mtime，与 gallery 以文件 mtime 为准的做法一致
        try:
            latest_mtime = max(p.stat().st_mtime for p in [caption_path, *image_files])
        except OSError as exc:
            logger.warning("读取素材包文件信息失败 %s: %s", package_dir.name, exc)
            continue
        generated = datetime.fromtimestamp(latest_mtime, tz=current.tzinfo).replace(microsecond=0)

        packages.append(
            {
                "key": package_dir.name,
                "date": date_str,
                "event": event,
                "event_label": gallery.EVENT_LABELS[event],
                "date_label_full": gallery.date_label_full(parsed_date),
                "package_title": (
                    f"{parsed_date.year}年{parsed_date.month}月{parsed_date.day}日 "
                    f"· {gallery.EVENT_LABELS[event]}"
                ),
                "caption": caption_path.read_text(encoding="utf-8").strip(),
                "images": [
                    {"name": p.name, "url": f"/static/douyin/{package_dir.name}/{p.name}"}
                    for p in image_files
                ],
                "image_count": len(image_files),
                "generated_at": generated.strftime("%Y-%m-%d %H:%M"),
                "generated_iso": generated.isoformat(),
                "generated_ago": gallery.humanize_age(current - generated),
            }
        )

    return packages


# --- 模块入口 ---


def run_generation(
    date: str | None = None, event: Literal["sunrise", "sunset"] | None = None
) -> Path | None:
    """
    生成抖音图文素材包的统一入口（CLI 与 Web 触发共用）。

    - 缺省时为 gallery Hero 事件（live -> upcoming -> latest）生成；
    - 指数数据缺失时降级生成（无城市榜、文案不含分值）；
    - 任一环节失败返回 None 并记日志，不向上抛异常。
    """
    logger.info("====== 开始执行抖音图文素材生成流程 ======")
    try:
        target_event = select_target_event(date=date, event=event)
        if target_event is None:
            return None

        score_grid = load_score_grid(target_event["date"], target_event["event"])
        top_score = float(score_grid.max()) if score_grid is not None else None
        cities = rank_cities(score_grid)

        package_dir = build_package(
            target_event, score_grid=score_grid, cities=cities, top_score=top_score
        )
        logger.info("====== 抖音图文素材生成流程执行完毕！ ======")
        return package_dir
    except Exception as exc:
        logger.error(f"❌ 抖音图文素材生成失败: {exc}", exc_info=True)
        return None
