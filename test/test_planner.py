# -*- Coding:UTF-8 -*- #
"""规划引擎单元测试：约束、预算、雨天、局部重规划。

覆盖范围：
    - 基本闭环：多日行程能排出结构、时长不重叠、预算分项可加总、结果可序列化；
    - 到达/返程时间对首日与末日可用时间窗的裁剪；
    - 天气参与决策：雨天优先室内景点，并统计雨天户外景点数；
    - 预算不足时给出 delta 与可执行的降预算建议；
    - 局部重规划：只重排目标当天，其余日期原样保留；
    - 未知城市必须显式报错，而不是静默返回空行程；
    - 种子数据完整性（城市数、每城 POI 数量、坐标非空）。

运行：
    .venv/Scripts/python.exe -m unittest discover -s test -t . -v

依赖：
    - 标准库 unittest / json / datetime，无第三方测试框架；
    - 被测的 planner 包及其自带种子数据（PoiRepository.from_json() 默认路径）。
"""
from __future__ import annotations

import json
import unittest
from datetime import date, datetime

from planner import (
    DayWeather,
    IntercityPlan,
    ItineraryPlanner,
    ItineraryReplanner,
    PoiRepository,
    PlannerConfig,
    TripRequest,
)
from planner.scheduler import DayWindow, schedule_day


class PlannerTest(unittest.TestCase):
    """规划器 / 重规划器的行为契约测试。

    用类级 fixture 复用同一份 POI 仓库与规划器实例：仓库是只读的种子数据，
    规划过程不修改它，因此 setUpClass 只加载一次即可，避免每个用例重复解析 JSON。
    """

    @classmethod
    def setUpClass(cls) -> None:
        """加载种子 POI 数据并构造规划器、重规划器与默认配置（全类共享）。"""
        cls.repo = PoiRepository.from_json()  # 默认读取仓库内置的种子 POI 数据
        cls.planner = ItineraryPlanner(cls.repo)
        cls.replanner = ItineraryReplanner(cls.repo)
        cls.config = PlannerConfig()  # 默认参数：城市中心、时间窗、片区上限等

    def request(self, **kwargs) -> TripRequest:
        """构造一个合法的基准请求，用例只覆盖自己关心的字段。

        默认值：北京 3 天、预算 3000、偏好历史与建筑。这样单测失败时
        可以确定是 kwargs 里的差异导致，而不是基准参数本身不合法。
        """
        base = dict(
            city="北京",
            start_date=date(2026, 12, 20),
            days=3,
            budget=3000,
            preferences=["历史", "建筑"],
        )
        base.update(kwargs)  # 用例传入的字段覆盖默认值
        return TripRequest(**base)

    # ---------- 基本闭环 ----------

    def test_plan_produces_structured_itinerary_without_conflicts(self):
        """核心闭环：产出多日行程、无开放时间冲突、必去项不丢、结果可序列化。

        验证的是「一次完整 plan() 调用后所有对外契约同时成立」：
        天数正确、每天非空、景点量足够、必去景点被安排、时间不重叠、
        预算可加总、to_dict() 能直接交给前端。
        """
        itinerary = self.planner.plan(self.request(must_visit=["故宫博物院"]))

        self.assertEqual(len(itinerary.days_plan), 3)  # 天数与请求一致
        # 3 天应至少排出 6 个景点（每天 2 个以上），否则等于行程太空
        self.assertGreaterEqual(itinerary.metrics.total_sights, 6)
        self.assertEqual(itinerary.metrics.open_time_conflicts, 0)  # 不得有开放时间冲突
        self.assertEqual(itinerary.metrics.must_visit_missing, [])  # must_visit 必须全部命中
        self.assertTrue(all(day.items for day in itinerary.days_plan))  # 不允许出现空白天

        # 每天内部不允许时间重叠
        for day in itinerary.days_plan:
            for previous, current in zip(day.items, day.items[1:]):
                # 后一项的开始时间不早于前一项的结束时间（含通勤/游览时长）
                self.assertGreaterEqual(current.start, previous.end, day.date)

        # 预算是分项之和，不是拍脑袋的总数
        budget = itinerary.budget
        self.assertAlmostEqual(
            budget.total,
            budget.tickets + budget.intercity + budget.lodging
            + budget.meals + budget.local_transport,
            places=2,
        )
        # 结构化结果必须可直接序列化给前端
        payload = json.dumps(itinerary.to_dict(), ensure_ascii=False)
        self.assertIn("days_plan", payload)

    def test_late_arrival_limits_first_day(self):
        """18:00 才落地时，首日只能安排极少量景点，且时间窗从 19:00 起算。"""
        itinerary = self.planner.plan(
            self.request(
                days=2,
                arrival_time=datetime(2026, 12, 20, 18, 0),
            )
        )
        # 傍晚到达后只剩一个晚间时段，最多塞 1 个景点
        self.assertLessEqual(itinerary.days_plan[0].sight_count, 1)
        # 首日窗口起点应被推到 19:00（到达时间 + 缓冲），而不是上午 9 点
        self.assertEqual(itinerary.days_plan[0].window_start.hour, 19)

    def test_intercity_times_are_injected_and_constrain_windows(self):
        """城际交通方案要回填到请求，并裁剪首/末日可用窗口与交通预算。"""
        intercity = IntercityPlan(
            mode="train",
            summary="G1 北京南 08:00 → 上海虹桥 12:30",
            arrival_time=datetime(2026, 12, 20, 12, 0),
            departure_time=datetime(2026, 12, 22, 18, 0),
            cost=553,
        )
        itinerary = self.planner.plan(self.request(), intercity=intercity)

        # 到达时间被写入最终请求，便于下游/前端复现规划依据
        self.assertEqual(itinerary.request.arrival_time, datetime(2026, 12, 20, 12, 0))
        # 首日窗口 = 到达时间 + 1 小时缓冲
        self.assertEqual(itinerary.days_plan[0].window_start, datetime(2026, 12, 20, 13, 0))
        # 末日窗口 = 发车时间 - 1.5 小时（留出前往车站的时间）
        self.assertEqual(itinerary.days_plan[-1].window_end, datetime(2026, 12, 22, 16, 30))
        # 城际票价必须进入预算分项，而不是被忽略
        self.assertEqual(itinerary.budget.intercity, 553)

    # ---------- 天气参与决策 ----------

    def test_rainy_day_prefers_indoor_poi(self):
        """雨天时，同片区候选里应优先选室内景点（此处应选 798 而非天坛）。"""
        rainy = DayWeather(date=date(2026, 12, 20), condition="小雨", is_rain=True)
        day = schedule_day(
            day_date=date(2026, 12, 20),
            window=DayWindow(
                start=datetime(2026, 12, 20, 9, 0),
                end=datetime(2026, 12, 20, 18, 0),
            ),
            # 天坛是户外、798 是室内（艺术区室内空间），构造一组可控候选
            pois=[self.repo.get("bj-temple-of-heaven"), self.repo.get("bj-798")],
            anchor=self.config.city_center("北京"),  # 片区聚类的参考中心点
            request=self.request(days=1),
            weather=rainy,
            config=self.config,
        )
        self.assertTrue(day.sights)  # 雨天也要能排出景点，不能直接空转
        self.assertEqual(day.sights[0].poi_id, "bj-798")  # 首个景点应为室内
        self.assertTrue(self.repo.get("bj-798").indoor)  # 确认候选数据本身标注为室内

    def test_rain_metric_counts_outdoor_sights(self):
        """雨天户外景点计数必须落在 [0, 总景点数] 区间内（用于质量评估）。"""
        weather = [DayWeather(date=date(2026, 12, 20), condition="中雨", is_rain=True)]
        itinerary = self.planner.plan(self.request(days=1), weather=weather)
        self.assertGreaterEqual(itinerary.metrics.rain_day_outdoor_sights, 0)
        # 户外景点数不可能超过当天排出的景点总数
        self.assertLessEqual(itinerary.metrics.rain_day_outdoor_sights, itinerary.metrics.total_sights)

    # ---------- 预算 ----------

    def test_low_budget_produces_delta_and_suggestions(self):
        """预算明显不足时，必须给出超支金额与可执行的省预算建议。"""
        itinerary = self.planner.plan(self.request(budget=800))
        self.assertGreater(itinerary.budget.delta, 0)  # delta > 0 表示超支
        # 建议里要明确写出「超出预算」，前端才能直接展示给用户
        self.assertTrue(any("超出预算" in text for text in itinerary.budget.suggestions))
        # 行程级 warnings 也要同步提示，避免只在一处可见
        self.assertTrue(any("超出预算" in text for text in itinerary.warnings))

    # ---------- 局部重规划 ----------

    def test_replace_poi_only_replans_target_day(self):
        """替换某个景点时，只允许重排该景点所在的那一天，其余日期逐字节保持不变。"""
        itinerary = self.planner.plan(self.request())
        old_day_index = next(
            index for index, day in enumerate(itinerary.days_plan) if day.sights
        )
        old_poi_id = itinerary.days_plan[old_day_index].sights[0].poi_id

        # 备选池按相似度/距离给出，数量上限 5
        alternatives = self.replanner.alternatives(itinerary, poi_id=old_poi_id, limit=5)
        self.assertTrue(alternatives)  # 种子数据下必须有备选，否则重规划功能不可用

        updated = None
        chosen = None
        for alternative in alternatives:
            try:
                updated = self.replanner.replace_poi(
                    itinerary,
                    old_poi_id=old_poi_id,
                    new_poi_id=alternative.id,
                )
                chosen = alternative
                break
            except ValueError:
                # 该备选排不进当天剩余时间窗（或违反约束），换下一个
                continue
        self.assertIsNotNone(updated, "所有备选都无法排入当天时间窗")
        self.assertEqual(updated.version, itinerary.version + 1)  # 版本号自增，便于前端比对
        self.assertIn(chosen.id, updated.used_poi_ids())  # 新景点已入行程
        self.assertNotIn(old_poi_id, updated.used_poi_ids())  # 旧景点已被移除

        # 其他日期必须原样保留，证明是增量重规划而不是整份重排
        for index, day in enumerate(itinerary.days_plan):
            if index == old_day_index:
                continue
            # 用 model_dump() 做深比较，任何字段变化（含顺序）都会被捕获
            self.assertEqual(
                updated.days_plan[index].model_dump(),
                day.model_dump(),
            )

    def test_unknown_city_raises(self):
        """城市不在种子数据中时必须抛 ValueError，不能返回空行程糊弄调用方。"""
        with self.assertRaises(ValueError):
            self.planner.plan(self.request(city="拉萨"))

    # ---------- 数据完整性 ----------

    def test_seed_data_is_valid(self):
        """种子数据自检：城市数量、每城 POI 下限、经纬度非空。

        规划质量高度依赖种子数据，所以数据缺陷要在测试阶段暴露，
        而不是等到线上排不出行程才发现。
        """
        self.assertGreaterEqual(len(self.repo.cities), 3)
        for city in ("北京", "上海", "成都"):
            pois = self.repo.by_city(city)
            self.assertGreaterEqual(len(pois), 12, city)  # 每城至少 12 条，保证可排 3 天
            for poi in pois:
                # lat/lng 为 0 是明显的占位脏数据，必须为真值
                self.assertTrue(poi.location.lat)
                self.assertTrue(poi.location.lng)


if __name__ == "__main__":
    # 允许直接运行该文件（verbosity=2 输出每条用例名，便于定位失败）
    unittest.main(verbosity=2)
