# -*- Coding:UTF-8 -*- #
"""POI 数据访问层。

当前从本地 JSON 种子库读取，接口保持稳定：
以后换成高德 POI 搜索 / SQLite / 向量召回，只要继续实现 recall() 即可。
"""
from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path

from .models import Poi

DEFAULT_SEED_PATH = Path(__file__).resolve().parent.parent / "data" / "poi_seed.json"


class PoiRepository:
    """POI 只读仓库：按 id / 城市索引，并提供带偏好的召回接口。"""

    def __init__(self, pois: list[Poi]):
        """建立 id 索引与城市分组索引。"""
        # 同时维护 id 索引与城市分组，避免每次查询都线性扫描全量数据
        self._pois: dict[str, Poi] = {poi.id: poi for poi in pois}
        self._by_city: dict[str, list[Poi]] = defaultdict(list)
        for poi in pois:
            self._by_city[poi.city].append(poi)

    @classmethod
    def from_json(cls, path: str | Path | None = None) -> "PoiRepository":
        """从 JSON 种子库加载。

        兼容两种结构：`{"pois": [...]}` 或直接是数组；
        每条记录都会经过 Pydantic 校验，脏数据会在启动时暴露。
        """
        seed_path = Path(path) if path else DEFAULT_SEED_PATH
        with seed_path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        records = payload.get("pois", payload) if isinstance(payload, dict) else payload
        return cls([Poi.model_validate(item) for item in records])

    @property
    def cities(self) -> list[str]:
        """返回种子库覆盖的城市列表，用于错误提示。"""
        return sorted(self._by_city)

    def get(self, poi_id: str) -> Poi | None:
        """按 id 精确取单个 POI，不存在时返回 None。"""
        return self._pois.get(poi_id)

    def by_city(self, city: str) -> list[Poi]:
        """返回城市全部 POI 的浅拷贝，防止调用方修改仓库内部列表。"""
        return list(self._by_city.get(city, []))

    def recall(
        self,
        city: str,
        *,
        preferences: list[str] | None = None,
        must_visit: list[str] | None = None,
        limit: int = 20,
        per_area_limit: int = 4,
    ) -> list[Poi]:
        """按偏好召回候选，而不是把全城 POI 塞给 LLM / 调度器。

        规则：
        - 必去项无条件进入候选，且不占片区配额；
        - 其余按「评分 + 标签命中」排序；
        - 同一片区最多取 per_area_limit 个，保证候选有地理多样性。
        """
        preferences = [p.strip() for p in (preferences or []) if p.strip()]
        must_keys = {m.strip().lower() for m in (must_visit or []) if m.strip()}
        city_pois = self.by_city(city)
        if not city_pois:
            return []

        def is_must(poi: Poi) -> bool:
            """判断该 POI 是否命中用户的必去项（id 或名称）。"""
            return poi.id.lower() in must_keys or poi.key in must_keys

        def score(poi: Poi) -> float:
            """召回排序分：评分 + 偏好标签命中 + 已核验加权。"""
            value = poi.rating * 2
            value += 6 * len(set(poi.tags) & set(preferences))
            if poi.verified:
                value += 1
            return value

        must_pois = [poi for poi in city_pois if is_must(poi)]
        rest = sorted((poi for poi in city_pois if not is_must(poi)), key=score, reverse=True)

        selected: list[Poi] = list(must_pois[:limit])
        area_count: dict[str, int] = defaultdict(int)
        for poi in must_pois:
            area_count[poi.area] += 1

        for poi in rest:
            if len(selected) >= limit:
                break
            if area_count[poi.area] >= per_area_limit:
                continue
            selected.append(poi)
            area_count[poi.area] += 1

        # 候选不足时放宽片区限制，避免小城市直接空行程
        if len(selected) < limit:
            selected_ids = {poi.id for poi in selected}
            for poi in rest:
                if len(selected) >= limit:
                    break
                if poi.id not in selected_ids:
                    selected.append(poi)
                    selected_ids.add(poi.id)
        return selected
