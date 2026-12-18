# tests/test_douyin.py
"""抖音图文素材模块单元测试。

设计要点：
1. 全程用 tmp_path + monkeypatch 伪造 outputs 目录与城市 CSV，不依赖真实数据；
2. 固定 gallery.now_local()，避免 Hero 选择随运行日期漂移；
3. 只测纯函数与产物文件，不启动 FastAPI（路由层测试在 test_server_routes.py）。
"""

import numpy as np
import pytest
import xarray as xr
from PIL import Image
from zoneinfo import ZoneInfo

from src.chromasky_toolkit import config, douyin, gallery
from datetime import datetime
from pathlib import Path

TZ = ZoneInfo("Asia/Shanghai")
FIXED_NOW = datetime(2026, 10, 21, 15, 13, tzinfo=TZ)

PACKAGE_CONTRACT_FIELDS = {
    "key",
    "date",
    "event",
    "event_label",
    "date_label_full",
    "package_title",
    "caption",
    "images",
    "image_count",
    "generated_at",
    "generated_iso",
    "generated_ago",
}


# ---------------------------------------------------------------------------
# 辅助与 fixture
# ---------------------------------------------------------------------------


@pytest.fixture
def douyin_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """伪造 douyin 模块涉及的全部目录/文件路径，返回路径字典。"""
    outputs_root = tmp_path / "outputs"
    map_root = outputs_root / "maps"
    webp_root = outputs_root / "maps_webp"
    calc_root = outputs_root / "calculations"
    douyin_root = outputs_root / "douyin"
    cities_csv = tmp_path / "map_data" / "china_cities.csv"

    monkeypatch.setattr(config, "MAP_OUTPUTS_DIR", map_root)
    monkeypatch.setattr(config, "MAP_WEBP_OUTPUTS_DIR", webp_root)
    monkeypatch.setattr(config, "CALCULATION_OUTPUTS_DIR", calc_root)
    monkeypatch.setattr(config, "DOUYIN_OUTPUTS_DIR", douyin_root)
    monkeypatch.setattr(config, "CITIES_CSV_PATH", cities_csv)
    monkeypatch.setattr(gallery, "now_local", lambda: FIXED_NOW)
    # 降低出图尺寸，加速图像合成测试
    monkeypatch.setattr(config, "DOUYIN_IMAGE_WIDTH", 360)
    monkeypatch.setattr(config, "DOUYIN_IMAGE_HEIGHT", 480)

    return {
        "maps_composite": map_root / "composite",
        "webp_composite": webp_root / "composite",
        "calculations": calc_root,
        "douyin": douyin_root,
        "cities_csv": cities_csv,
    }


def _write_composite_map(directory: Path, key: str, *, ext: str = "png") -> Path:
    """写一张真实的小尺寸 PNG/WebP 综合图（纯色即可，PIL 能打开）。"""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"glow_index_composite_{key}.{ext}"
    Image.new("RGB", (64, 48), (20, 20, 30)).save(path)
    return path


def _write_score_file(
    calc_root: Path, date_str: str, time_str: str, peak: float
) -> Path:
    """写一个含 final_score 的小型指数结果 .nc 文件。"""
    date_dir = calc_root / date_str
    date_dir.mkdir(parents=True, exist_ok=True)
    lats = np.arange(30.0, 40.0, 1.0)
    lons = np.arange(110.0, 120.0, 1.0)
    data = np.full((len(lats), len(lons)), peak * 0.6, dtype=np.float32)
    data[3, 5] = peak  # 峰值点固定在 (33°N, 115°E)
    ds = xr.Dataset(
        {"final_score": (("latitude", "longitude"), data)},
        coords={"latitude": lats, "longitude": lons},
    )
    path = date_dir / f"glow_index_result_{time_str}.nc"
    ds.to_netcdf(path)
    return path


def _make_event(**overrides) -> dict:
    """构造 build_package 需要的最小事件对象（字段与 gallery 契约一致）。"""
    event = {
        "key": "2026-10-21_sunset",
        "date": "2026-10-21",
        "date_label": "10月21日 周二",
        "date_label_full": "2026年10月21日 周二",
        "weekday": "周二",
        "day_label": "今天",
        "event": "sunset",
        "event_label": "日落",
        "window_text": "17:00 – 20:00",
        "start_iso": "2026-10-21T17:00:00+08:00",
        "end_iso": "2026-10-21T20:00:00+08:00",
        "generated_at": "2026-10-21 15:02",
        "generated_iso": "2026-10-21T15:02:11+08:00",
        "generated_ago": "11 分钟前",
        "image_url": "/static/maps_webp/composite/glow_index_composite_2026-10-21_sunset.webp",
        "image_name": "glow_index_composite_2026-10-21_sunset.webp",
        "image_title": "2026年10月21日 日落 · 17:00 – 20:00",
        "status": "upcoming",
        "is_upcoming": True,
        "relative_days": 0,
    }
    event.update(overrides)
    return event


def _make_cities_csv(path: Path) -> None:
    """写一个迷你城市表（列名与真实 china_cities.csv 一致）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "name,name_en,lat,lon\n"
        "杭州,Hangzhou,30.25,120.17\n"
        "上海,Shanghai,31.23,121.47\n"
        "武汉,Wuhan,30.59,114.31\n"
        "乌鲁木齐,Urumqi,43.83,87.62\n",  # 经度在网格外，插值为 NaN
        encoding="utf-8",
    )


def _east_score_grid() -> xr.DataArray:
    """构造「分数自西向东线性升高」的网格：经度 100->130 对应分数 0->1。"""
    lats = np.arange(20.0, 50.0, 0.25)
    lons = np.arange(100.0, 130.0, 0.25)
    data = np.tile((lons - 100.0) / 30.0, (len(lats), 1)).astype(np.float32)
    return xr.DataArray(
        data, coords={"latitude": lats, "longitude": lons}, dims=("latitude", "longitude")
    )


# ---------------------------------------------------------------------------
# 文案生成 build_caption
# ---------------------------------------------------------------------------


class TestBuildCaption:
    def test_sunset_with_cities(self):
        event = _make_event()
        cities = [
            {"name": "杭州", "score": 0.86},
            {"name": "上海", "score": 0.78},
            {"name": "南京", "score": 0.71},
            {"name": "武汉", "score": 0.65},
        ]
        caption = douyin.build_caption(event, cities, top_score=0.86)

        assert "晚霞指数预报来啦🌇" in caption
        # 文案只预览前 3 个城市
        assert "杭州 0.86 / 上海 0.78 / 南京 0.71" in caption
        assert "武汉" not in caption
        assert "2026年10月21日 周二" in caption
        assert "17:00 – 20:00" in caption
        assert "#晚霞 #日落" in caption
        assert "#火烧云" in caption

    def test_sunrise_uses_dawn_labels(self):
        event = _make_event(event="sunrise", event_label="日出")
        caption = douyin.build_caption(event, [], top_score=None)

        assert "朝霞指数预报🌅" in caption
        assert "#朝霞 #日出" in caption
        assert "#晚霞" not in caption
        # 无数据时不出现城市行
        assert "最值得关注" not in caption

    def test_low_score_fallback_wording(self):
        event = _make_event()
        caption = douyin.build_caption(event, [], top_score=0.18, min_score=0.4)

        assert "观赏条件一般" in caption
        assert "最值得关注" not in caption

    def test_no_data_generic_wording(self):
        event = _make_event()
        caption = douyin.build_caption(event, [], top_score=None)

        assert "晚霞指数预报🌇" in caption
        assert "观赏条件一般" not in caption


# ---------------------------------------------------------------------------
# 城市排名 rank_cities
# ---------------------------------------------------------------------------


class TestRankCities:
    def test_rank_sorted_and_threshold(self, douyin_env):
        _make_cities_csv(douyin_env["cities_csv"])
        grid = _east_score_grid()

        ranked = douyin.rank_cities(grid, top_n=2)

        # 上海(121.47°E→0.72) > 杭州(120.17°E→0.67)，top_n=2 时武汉落榜
        assert [c["name"] for c in ranked] == ["上海", "杭州"]
        assert ranked[0]["score"] == pytest.approx(0.72, abs=0.01)
        assert ranked[1]["score"] == pytest.approx(0.67, abs=0.01)

    def test_min_score_filters_cities(self, douyin_env):
        _make_cities_csv(douyin_env["cities_csv"])
        grid = _east_score_grid()

        ranked = douyin.rank_cities(grid, top_n=5, min_score=0.9)
        assert ranked == []

    def test_out_of_grid_city_skipped(self, douyin_env):
        _make_cities_csv(douyin_env["cities_csv"])
        grid = _east_score_grid()

        ranked = douyin.rank_cities(grid, top_n=10)
        # 乌鲁木齐(87.6°E) 在网格外，插值为 NaN，必须被排除
        assert all(c["name_en"] != "Urumqi" for c in ranked)

    def test_none_grid_returns_empty(self, douyin_env):
        assert douyin.rank_cities(None) == []

    def test_missing_csv_returns_empty(self, douyin_env):
        ranked = douyin.rank_cities(_east_score_grid())
        assert ranked == []


# ---------------------------------------------------------------------------
# 指数网格读取 load_score_grid
# ---------------------------------------------------------------------------


class TestLoadScoreGrid:
    def test_max_over_window_and_zero_skipped(self, douyin_env):
        date_str = "2026-10-21"
        _write_score_file(douyin_env["calculations"], date_str, "1700", peak=0.5)
        _write_score_file(douyin_env["calculations"], date_str, "1800", peak=0.7)
        _write_score_file(douyin_env["calculations"], date_str, "1900", peak=0.0)  # 全零占位
        _write_score_file(douyin_env["calculations"], date_str, "2000", peak=0.3)

        grid = douyin.load_score_grid(date_str, "sunset")

        assert grid is not None
        # 窗口内逐格取最大：峰值点应为 0.7（1900 的全零占位被排除）
        assert float(grid.max()) == pytest.approx(0.7, abs=1e-6)
        assert "latitude" in grid.dims and "longitude" in grid.dims

    def test_no_data_returns_none(self, douyin_env):
        assert douyin.load_score_grid("2026-10-21", "sunset") is None

    def test_uses_target_date_season_window(self, douyin_env):
        # 冬季（12 月）日落窗口为 17:00–20:00；夏季窗口完全不同，
        # 若按当前月份选季节将读不到 12 月日期的文件
        date_str = "2026-12-21"
        for time_str in ("1700", "1800", "1900", "2000"):
            _write_score_file(douyin_env["calculations"], date_str, time_str, peak=0.6)

        grid = douyin.load_score_grid(date_str, "sunset")

        assert grid is not None
        assert float(grid.max()) == pytest.approx(0.6, abs=1e-6)


# ---------------------------------------------------------------------------
# 目标事件选择 select_target_event
# ---------------------------------------------------------------------------


class TestSelectTargetEvent:
    def test_default_picks_hero_upcoming(self, douyin_env):
        _write_composite_map(douyin_env["webp_composite"], "2026-10-21_sunset", ext="webp")
        _write_composite_map(douyin_env["webp_composite"], "2026-10-22_sunrise", ext="webp")

        target = douyin.select_target_event()

        assert target is not None
        # FIXED_NOW=10/21 15:13：10/21 日落尚未开始，是最近的 upcoming 事件
        assert target["key"] == "2026-10-21_sunset"

    def test_explicit_match_and_miss(self, douyin_env):
        _write_composite_map(douyin_env["webp_composite"], "2026-10-21_sunset", ext="webp")

        assert douyin.select_target_event(date="2026-10-21", event="sunset")["key"] == "2026-10-21_sunset"
        assert douyin.select_target_event(date="2026-01-01", event="sunrise") is None

    def test_partial_args_rejected(self, douyin_env):
        assert douyin.select_target_event(date="2026-10-21") is None
        assert douyin.select_target_event(event="sunset") is None
        assert douyin.select_target_event(event="moonrise") is None

    def test_no_archive_returns_none(self, douyin_env):
        assert douyin.select_target_event() is None


# ---------------------------------------------------------------------------
# 素材包构建 build_package 与扫描 scan_packages
# ---------------------------------------------------------------------------


class TestBuildPackage:
    def test_full_package_outputs(self, douyin_env):
        key = "2026-10-21_sunset"
        _write_composite_map(douyin_env["maps_composite"], key)
        event = _make_event()
        cities = [
            {"name": "杭州", "name_en": "Hangzhou", "lat": 30.25, "lon": 120.17, "score": 0.86},
            {"name": "上海", "name_en": "Shanghai", "lat": 31.23, "lon": 121.47, "score": 0.78},
        ]

        package_dir = douyin.build_package(
            event, cities=cities, top_score=0.86, output_dir=douyin_env["douyin"]
        )

        assert package_dir == douyin_env["douyin"] / key
        cover = Image.open(package_dir / "01_cover.png")
        assert cover.size == (360, 480)  # monkeypatch 后的 3:4 画布
        assert Image.open(package_dir / "02_map.png").size == (360, 480)
        assert Image.open(package_dir / "03_cities.png").size == (360, 480)
        caption_text = (package_dir / "caption.txt").read_text(encoding="utf-8")
        assert caption_text == douyin.build_caption(event, cities, top_score=0.86)

    def test_without_cities_skips_city_card(self, douyin_env):
        key = "2026-10-21_sunset"
        _write_composite_map(douyin_env["maps_composite"], key)
        package_dir = douyin.build_package(
            _make_event(), cities=[], top_score=None, output_dir=douyin_env["douyin"]
        )

        assert (package_dir / "01_cover.png").exists()
        assert (package_dir / "02_map.png").exists()
        assert not (package_dir / "03_cities.png").exists()

    def test_missing_map_source_raises(self, douyin_env):
        with pytest.raises(FileNotFoundError):
            douyin.build_package(_make_event(), output_dir=douyin_env["douyin"])

    def test_regeneration_is_idempotent(self, douyin_env):
        key = "2026-10-21_sunset"
        _write_composite_map(douyin_env["maps_composite"], key)
        event = _make_event()
        first = douyin.build_package(event, cities=[], top_score=None, output_dir=douyin_env["douyin"])
        second = douyin.build_package(event, cities=[], top_score=None, output_dir=douyin_env["douyin"])

        assert first == second
        assert (second / "caption.txt").read_text(encoding="utf-8")


class TestScanPackages:
    def _write_fake_package(self, root: Path, key: str, *, with_caption: bool = True) -> Path:
        package_dir = root / key
        package_dir.mkdir(parents=True, exist_ok=True)
        (package_dir / "01_cover.png").write_bytes(b"png")
        (package_dir / "02_map.png").write_bytes(b"png")
        if with_caption:
            (package_dir / "caption.txt").write_text("晚霞指数预报来啦🌇", encoding="utf-8")
        return package_dir

    def test_scan_valid_packages_desc(self, douyin_env):
        root = douyin_env["douyin"]
        self._write_fake_package(root, "2026-10-21_sunset")
        self._write_fake_package(root, "2026-10-20_sunset")

        packages = douyin.scan_packages()

        assert [p["key"] for p in packages] == ["2026-10-21_sunset", "2026-10-20_sunset"]
        assert set(packages[0]) == PACKAGE_CONTRACT_FIELDS
        assert packages[0]["event_label"] == "日落"
        assert packages[0]["image_count"] == 2
        assert all(
            img["url"].startswith("/static/douyin/2026-10-21_sunset/")
            for img in packages[0]["images"]
        )
        assert "晚霞指数预报来啦" in packages[0]["caption"]

    def test_invalid_dirs_skipped(self, douyin_env):
        root = douyin_env["douyin"]
        self._write_fake_package(root, "2026-10-21_sunset")
        self._write_fake_package(root, "2026-10-20_sunset", with_caption=False)  # 缺 caption.txt
        self._write_fake_package(root, "not-a-key")  # 无法解析事件类型
        self._write_fake_package(root, "2026-13-40_sunset")  # 非法日期
        (root / "stray.png").write_bytes(b"png")  # 文件而非目录

        packages = douyin.scan_packages()

        assert [p["key"] for p in packages] == ["2026-10-21_sunset"]

    def test_missing_root_returns_empty(self, douyin_env):
        assert douyin.scan_packages() == []


# ---------------------------------------------------------------------------
# 入口 run_generation（端到端，全部基于伪造数据）
# ---------------------------------------------------------------------------


class TestRunGeneration:
    def test_end_to_end_generation(self, douyin_env):
        _write_composite_map(douyin_env["maps_composite"], "2026-10-21_sunset")
        _make_cities_csv(douyin_env["cities_csv"])
        for time_str in ("1700", "1800", "1900", "2000"):
            _write_score_file(douyin_env["calculations"], "2026-10-21", time_str, peak=0.9)

        package_dir = douyin.run_generation()

        assert package_dir is not None
        assert package_dir.name == "2026-10-21_sunset"
        assert (package_dir / "01_cover.png").exists()
        assert (package_dir / "02_map.png").exists()
        assert (package_dir / "03_cities.png").exists()  # 指数峰值 0.9 > 阈值，有城市上榜
        caption = (package_dir / "caption.txt").read_text(encoding="utf-8")
        assert "最值得关注" in caption

    def test_returns_none_when_no_archive(self, douyin_env):
        assert douyin.run_generation() is None

    def test_degrades_gracefully_without_score_data(self, douyin_env):
        # 有综合图但无计算结果：仍应生成两图 + 通用文案，不抛异常
        _write_composite_map(douyin_env["maps_composite"], "2026-10-21_sunset")

        package_dir = douyin.run_generation()

        assert package_dir is not None
        assert not (package_dir / "03_cities.png").exists()
        caption = (package_dir / "caption.txt").read_text(encoding="utf-8")
        assert "最值得关注" not in caption
