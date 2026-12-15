# -*- Coding:UTF-8 -*- #
"""
@filename:test_poi_pipeline.py
@author:skmgt
@time:2026-12-15
@description: POI 数据流水线的关键约束测试

只测「静默出错会毁掉行程」的地方，不测实现细节：
    - 坐标转换漏做 → 距离偏 500m，片区聚类失效
    - 跨源对齐把两个不同景点合并 → 用户行程少了景点
    - 导出结构不被 Pydantic 接受 → 到 planner 才崩
    - 远郊景区混入核心圈 → 一天行程跨 60km

测试范围：
    - utils.coord_transform：WGS-84 / GCJ-02 往返稳定性、偏移量级、境外不偏移；
    - utils.poi_align：名称归一化与相似度（防止不同景点被误合并）；
    - utils.poi_export：导出记录能被 planner.models.Poi 接受、溯源字段、
      远郊打标与评分惩罚、area 兜底、园中园剔除；
    - utils.osm_poi：OSM 名称过滤与质量门槛，过滤规划用地编号、商户自标场馆。

运行：
    .venv/Scripts/python.exe -m unittest discover -s test -t . -v
    # 也可单独运行本文件
    .venv/Scripts/python.exe -m unittest test.test_poi_pipeline -v

依赖：
    - 标准库 unittest / pathlib；
    - pydantic（经由 planner.models.Poi 间接使用）；
    - 仓库根目录下的 planner、utils 包；下面把 ROOT 插入 sys.path，
      保证直接运行本文件时也能导入项目模块。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# 把仓库根目录加入 sys.path，使 `python test/test_poi_pipeline.py` 这种直接运行方式
# 也能 import planner / utils，而不必先设置 PYTHONPATH
sys.path.insert(0, str(ROOT))

# noqa: E402 —— 下面的导入必须在 sys.path 调整之后，故意不在文件顶部
from planner.models import Poi  # noqa: E402
from utils.coord_transform import (  # noqa: E402
    LatLng,
    distance_m,
    gcj02_to_wgs84,
    wgs84_to_gcj02,
)
from utils.poi_align import Candidate, normalize_name, similar  # noqa: E402


class TestCoordTransform(unittest.TestCase):
    """坐标系转换契约：可逆、量级真实、境外不偏移。"""

    def test_roundtrip_is_stable(self):
        """GCJ→WGS→GCJ 必须回到原点，否则来回转换会累积漂移。"""
        # 取北京、上海、成都三个不同纬度的点，避免只在单一纬度上碰巧通过
        for lat, lng in [(39.9163, 116.3972), (31.2304, 121.4737), (30.6830, 104.0130)]:
            wgs = gcj02_to_wgs84(lat, lng)
            back = wgs84_to_gcj02(wgs.lat, wgs.lng)
            # 往返误差须小于 1cm，否则连续转换会让坐标越漂越远
            self.assertLess(distance_m(LatLng(lat, lng), back), 0.01)

    def test_offset_magnitude_matches_reality(self):
        """北京地区的 GCJ-02 偏移应在数百米量级，太小说明公式写错。"""
        gcj = wgs84_to_gcj02(39.915556, 116.390833)
        offset = distance_m(LatLng(39.915556, 116.390833), gcj)
        # 北京一带实测偏移约 500~600m；超出区间说明系数或常量有误
        self.assertGreater(offset, 300)
        self.assertLess(offset, 900)

    def test_forbidden_city_keeps_original(self):
        """境外不做火星偏移。"""
        # 东京塔附近坐标：不在中国境内，必须原样返回
        out = wgs84_to_gcj02(35.6812, 139.7671)
        self.assertEqual((out.lat, out.lng), (35.6812, 139.7671))


class TestNameNormalize(unittest.TestCase):
    """名称归一化 + 相似度：既要合并同一景点的不同写法，又不能把不同景点并到一起。"""

    def test_suffix_variants_collapse(self):
        """同一景点的常见写法应收敛到同一 key。"""
        cases = [
            ("故宫博物院", "故宫"),  # 「博物院」是后缀
            ("故宫景区", "故宫"),  # 「景区」是后缀
            ("上海博物馆", "上海博物馆"),  # 本身就是规范名，必须保持不变
        ]
        for raw, expected in cases:
            self.assertEqual(normalize_name(raw, "北京"), normalize_name(expected, "北京"))

    def test_brackets_ignored(self):
        """括号里通常是并列名或英文名，不应影响匹配。"""
        # 「（通州）」属于分部说明，归一化后应与其不带括号的写法等价
        self.assertEqual(
            normalize_name("北京（通州）大运河文化旅游景区", "北京"),
            normalize_name("大运河文化旅游景区", "北京"),
        )

    def test_different_places_not_similar(self):
        """短名必须完全一致，防止「天坛」把「地坛」吃掉。"""
        # 仅相差一个字的短名（天坛/地坛）是不同景点，不能判为相似
        self.assertFalse(similar(normalize_name("天坛公园"), normalize_name("地坛公园")))
        # 同一景点的简写（天坛公园 vs 天坛）则必须判为相似
        self.assertTrue(similar(normalize_name("天坛公园"), normalize_name("天坛")))


class TestExportRecord(unittest.TestCase):
    """导出记录契约：字段齐备、可被 Pydantic 接受、片区与评分规则正确。"""

    def _cand(self, **kw):
        """构造一个「故宫」基准候选，用例只需覆盖自己要改的字段。"""
        base = dict(
            name="故宫博物院", city="北京", lat=39.9163, lng=116.3972,
            source="a5", priority=1, category="人文",
        )
        base.update(kw)
        return Candidate(**base)

    def test_record_validates_against_model(self):
        """导出的每条记录都必须能被 Poi 接受，否则入库即崩。"""
        from utils.poi_export import to_record

        rec = to_record(self._cand(coordinate_source="wgs84->gcj02"), as_of="2026-12-15")
        poi = Poi.model_validate(rec)  # 校验失败会直接抛 ValidationError
        self.assertEqual(poi.name, "故宫博物院")
        # 转换链必须原样保留，否则无法追溯坐标是怎么来的
        self.assertEqual(poi.coordinate_source, "wgs84->gcj02")
        self.assertEqual(poi.as_of, "2026-12-15")

    def test_new_traceability_fields_present(self):
        """每条记录都要能回答「坐标哪来的」「数据多旧」。"""
        from utils.poi_export import to_record

        rec = to_record(self._cand(coordinate_source="wgs84->gcj02"), as_of="2026-12-15")
        self.assertTrue(rec["coordinate_source"])  # 坐标来源非空
        self.assertEqual(rec["as_of"], "2026-12-15")  # 数据时点透传到记录

    def test_suburb_tag_applied(self):
        """超过 20km 的景区要打远郊标签，否则会挤掉核心圈景点。"""
        from utils.poi_export import to_record

        # 八达岭附近，距市中心约 60km
        rec = to_record(self._cand(name="八达岭长城", lat=40.354167, lng=116.006944), as_of="2026-12-15")
        self.assertEqual(rec["zone"], "suburb")  # 片区判定为远郊
        self.assertIn("远郊", rec["tags"])  # 标签同步，供后续筛选使用

    def test_core_not_tagged(self):
        """市中心景点应归属 core，且不得带「远郊」标签。"""
        from utils.poi_export import to_record

        rec = to_record(self._cand(), as_of="2026-12-15")
        self.assertEqual(rec["zone"], "core")
        self.assertNotIn("远郊", rec["tags"])

    def test_suburb_rating_is_penalised(self):
        """远郊必须压低评分，否则一日游候选会挤掉市区主力景点。"""
        from utils.poi_export import to_record

        core = to_record(self._cand(name="故宫博物院"), as_of="2026-12-15")
        far = to_record(self._cand(name="八达岭长城", lat=40.354167, lng=116.006944), as_of="2026-12-15")
        self.assertLess(far["rating"], core["rating"])  # 远郊评分严格低于市区
        self.assertGreaterEqual(far["rating"], 3.0)  # 但也不能压到不合格，八达岭仍是 5A

    def test_area_never_empty(self):
        """scheduler 用 area 做片区计数，空值会让 per_area_limit 失效。"""
        from utils.poi_export import to_record

        # 即使源数据 area 为空，导出层也要兜底出可用的片区名
        rec = to_record(self._cand(area=""), as_of="2026-12-15")
        self.assertTrue(rec["area"])


class TestOsmNameFilter(unittest.TestCase):
    """OSM 名称过滤：剔除规划用地编号类名称，保留真实地标，并设质量门槛。"""

    def test_reject_planning_codes(self):
        """带地块编号/序号的规划用地名称不是景点，应全部剔除。"""
        from utils.osm_poi import _is_valid_name

        for bad in ["056地块绿化用地", "3号观景平台", "0304广场", "十八号", "青山健身广场"]:
            self.assertFalse(_is_valid_name(bad), f"应剔除: {bad}")

    def test_keep_real_landmarks(self):
        """真实景点名（含数字/艺术区等形态）不能被误杀。"""
        from utils.osm_poi import _is_valid_name

        for good in ["故宫博物院", "北海公园", "798艺术区", "杜甫草堂博物馆"]:
            self.assertTrue(_is_valid_name(good), f"不应剔除: {good}")

    def test_commercial_self_tagged_museum_rejected(self):
        """OSM 里有商户把自己标成 museum，无外部证据时不该进候选池。"""
        from utils.osm_poi import _meets_quality_bar

        self.assertFalse(_meets_quality_bar("博物馆", "天福茗茶", "", ""))  # 茶 shop 自称博物馆
        self.assertFalse(_meets_quality_bar("乐园", "斯坦星球科创编程", "", ""))  # 培训机构自称乐园
        self.assertFalse(_meets_quality_bar("博物馆", "Encuéntrate con México", "", ""))  # 外文商户名
        # 有 wikidata 就放行，即使名字像商户
        self.assertTrue(_meets_quality_bar("博物馆", "天福茗茶", "Q123", ""))

    def test_official_venue_kept_without_evidence(self):
        """官方场馆没有 wikidata 也要保留，否则会漏掉大量真博物馆。"""
        from utils.osm_poi import _meets_quality_bar

        # 名字含「博物馆/美术馆」等官方机构词，视为可信，无需外部证据
        self.assertTrue(_meets_quality_bar("博物馆", "中国地质博物馆", "", ""))
        self.assertTrue(_meets_quality_bar("美术馆", "上海外滩美术馆", "", ""))


class TestDropChildPois(unittest.TestCase):
    """园中园剔除：实测 OSM 把迪士尼 23 个 ride、颐和园清晏舫都收进来了。

    剔除规则要足够精准：园内游乐项目/单体建筑要删，紧邻的独立场馆不能误删。
    """

    def _cand(self, name, city="上海", lat=31.1443, lng=121.6570, **kw):
        """构造 OSM 来源的候选 POI，默认落在迪士尼园区坐标附近。"""
        from utils.poi_align import Candidate

        base = dict(
            name=name, city=city, lat=lat, lng=lng,
            source="osm", priority=3, category="景点",
            tags=["attraction"], source_ids={"osm": "node/1"},
        )
        base.update(kw)
        return Candidate(**base)

    def test_rides_inside_theme_park_removed(self):
        """迪士尼园内的游乐项目要删掉，但乐园本体保留。"""
        from utils.poi_export import drop_child_pois

        park = self._cand(
            "上海迪士尼乐园", category="乐园", tags=["theme_park"],
            source_ids={"osm": "way/1"},
        )
        # 创极速光轮是园内 ride，坐标在乐园范围内
        ride = self._cand("创极速光轮", lat=31.1434, lng=121.6600)
        kept, n = drop_child_pois([park, ride])
        names = [c.name for c in kept]
        self.assertEqual(n, 1)  # 恰好剔除 1 条
        self.assertIn("上海迪士尼乐园", names)
        self.assertNotIn("创极速光轮", names)

    def test_museum_near_park_kept(self):
        """紧贴乐园的独立博物馆不能被当成园内项目删掉。"""
        from utils.poi_export import drop_child_pois

        park = self._cand(
            "北京石景山游乐园", lat=39.9130, lng=116.2080,
            category="娱乐", tags=["theme_park"],
        )
        # 距离很近，但分类是博物馆，属于独立场馆，必须保留
        museum = self._cand(
            "北京市石景山区科技馆", lat=39.9140, lng=116.2100, category="博物馆",
            tags=["museum"],
        )
        kept, _ = drop_child_pois([park, museum])
        self.assertIn("北京市石景山区科技馆", [c.name for c in kept])

    def test_palace_sub_building_removed(self):
        """景区内的单体建筑（钟表馆/排云殿）要删，太庙国子监不能误伤。"""
        from utils.poi_export import drop_child_pois

        anchor = self._cand(
            "故宫博物院", city="北京", lat=39.9163, lng=116.3972,
            source="a5", priority=1, source_ids={"a5": "gugong"},
        )
        # 钟表馆在故宫院内，是单体展馆，应被剔除
        sub = self._cand("钟表馆", city="北京", lat=39.9160, lng=116.3980, category="博物馆")
        # 太庙紧邻故宫但是独立景点，必须保留
        tai_miao = self._cand("太庙", city="北京", lat=39.9130, lng=116.3980)

        kept, n = drop_child_pois([anchor, sub, tai_miao])
        names = [c.name for c in kept]
        self.assertNotIn("钟表馆", names)
        self.assertIn("太庙", names)
        self.assertIn("故宫博物院", names)


if __name__ == "__main__":
    # 支持直接运行本文件；默认 verbosity 即可
    unittest.main()
