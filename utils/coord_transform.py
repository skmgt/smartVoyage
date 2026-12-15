# -*- Coding:UTF-8 -*- #
"""
@filename:coord_transform.py
@author:skmgt
@time:2026-12-15
@description: WGS-84 / GCJ-02 坐标互转（纯 Python，无第三方依赖）

为什么必须有这一步：
    各数据源的坐标系并不一致，直接混用会让调度器的距离全部失真。

    - OpenStreetMap、Wikipedia、Wikidata、以及大部分 5A 名单 → WGS-84
    - 高德、腾讯、以及本项目的 planner/poi_seed.json → GCJ-02

    北京地区两者相差约 500~600 米，跨城叠加后「同一天同一片区」的判定会失效。

算法本身是公开的确定性偏移（GCJ-02 由 WGS-84 经非线性加密得到），
不属于逆推近似，因此可以单元测试；逆向用迭代收敛，误差 < 1e-7 度。

输入 / 输出：
    输入均为 (lat, lng) 浮点度值，输出为 LatLng 数据类或米制距离，纯计算无 IO。
    本模块不读写文件、不发网络请求，可作为纯函数被单测覆盖。

被谁调用：
    utils/sources.py   把 5A / 和风的 WGS-84 坐标换成 GCJ-02
    utils/osm_poi.py   OSM 原始坐标转 GCJ-02 后落盘
    utils/poi_align.py 跨源对齐时用 distance_m 判断是否同一实体
    utils/poi_export.py 计算 POI 到市中心的距离，做核心圈/远郊分层

外部依赖：
    仅标准库 math / dataclasses，无第三方包，避免在数据管道里引入安装成本。
"""
from __future__ import annotations

import math
from dataclasses import dataclass

# GCJ-02 使用的克拉索夫斯基椭球参数
_A = 6378245.0
_EE = 0.00669342162296594323


@dataclass(frozen=True)
class LatLng:
    """一对经纬度（度）。frozen=True 让它可哈希、可安全共享，避免下游误改。"""

    lat: float
    lng: float

    def as_tuple(self) -> tuple[float, float]:
        """返回 (lat, lng) 元组，用于落盘 JSON 或与外部接口按位置参数对接。"""
        return (self.lat, self.lng)


def _out_of_china(lat: float, lng: float) -> bool:
    """GCJ-02 只在中国大陆范围内有意义，境外不应做偏移。

    参数：
        lat / lng：待判定的坐标（度）。
    返回：
        True 表示落在 GCJ-02 覆盖范围之外，调用方应原样返回坐标。
    """
    return not (72.004 <= lng <= 137.8347 and 0.8293 <= lat <= 55.8271)


def _transform_lat(x: float, y: float) -> float:
    """GCJ-02 纬度偏移量的原始多项式（未经椭球投影换算）。

    参数：
        x = lng - 105.0，y = lat - 35.0，即以 (105°E, 35°N) 为原点的差值。
    返回：
        以「米」为量纲的纬度偏移，还需 wgs84_to_gcj02 里除以椭球系数才变成度。

    实现就是公开的标准公式：多项式主体 + 多组正弦扰动，
    这些正弦项是为了拟合真实偏移曲面，没有可简化的物理含义。
    """
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * math.pi) + 320.0 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lng(x: float, y: float) -> float:
    """GCJ-02 经度偏移量的原始多项式，参数与返回含义同 _transform_lat。

    纬度与经度用的是同一套多项式骨架，但系数不同（这正是偏移呈非线性的原因）。
    """
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
    return ret


def wgs84_to_gcj02(lat: float, lng: float) -> LatLng:
    """WGS-84（GPS/OSM）→ GCJ-02（高德/腾讯）。

    参数：
        lat / lng：WGS-84 经纬度（度）。
    返回：
        GCJ-02 坐标；境外坐标原样返回（GCJ-02 在境外无意义）。
    """
    if _out_of_china(lat, lng):
        return LatLng(lat, lng)
    # 先把绝对坐标搬到 (105°E, 35°N) 原点附近，多项式在该区间内拟合最准
    d_lat = _transform_lat(lng - 105.0, lat - 35.0)
    d_lng = _transform_lng(lng - 105.0, lat - 35.0)
    # 克拉索夫斯基椭球：把上面算出的米制偏移换算成「度」
    rad_lat = lat / 180.0 * math.pi
    magic = math.sin(rad_lat)
    magic = 1 - _EE * magic * magic
    sqrt_magic = math.sqrt(magic)
    # 纬度方向按子午圈曲率半径缩放，经度方向按卯酉圈曲率半径 × cos(纬度) 缩放
    d_lat = (d_lat * 180.0) / ((_A * (1 - _EE)) / (magic * sqrt_magic) * math.pi)
    d_lng = (d_lng * 180.0) / (_A / sqrt_magic * math.cos(rad_lat) * math.pi)
    return LatLng(lat + d_lat, lng + d_lng)


def gcj02_to_wgs84(lat: float, lng: float) -> LatLng:
    """GCJ-02 → WGS-84，用不动点迭代反解，误差 < 1e-7 度。

    GCJ-02 没有解析逆函数，所以采用不动点法：
    以输入坐标作为初值，反复用正向公式算出「正向得到的 GCJ 坐标」，
    再用目标值与它的差值去修正初值。6 轮足够收敛到 1e-7 度（约 1cm）。

    参数：
        lat / lng：GCJ-02 经纬度（度）。
    返回：
        对应的 WGS-84 坐标；境外坐标原样返回。
    """
    if _out_of_china(lat, lng):
        return LatLng(lat, lng)
    # 先反解一次作为初值，再迭代校正
    wgs = LatLng(lat, lng)
    for _ in range(6):
        guess = wgs84_to_gcj02(wgs.lat, wgs.lng)
        # 残差 = 目标 GCJ 坐标 - 当前猜测的正向结果，直接叠加到猜测值上
        wgs = LatLng(
            wgs.lat + (lat - guess.lat),
            wgs.lng + (lng - guess.lng),
        )
        # 残差已足够小就提前退出，省掉剩余轮次
        if abs(guess.lat - lat) < 1e-9 and abs(guess.lng - lng) < 1e-9:
            break
    return wgs


def to_gcj02(lat: float, lng: float, source: str) -> LatLng:
    """按源坐标系统一转成 GCJ-02。

    source 取值：wgs84 / gcj02 / 未知（默认按 wgs84 处理并需要人工复核）。

    参数：
        lat / lng：原始坐标（度）。
        source：数据源声明的坐标系，大小写与连字符写法都容忍。
    返回：
        GCJ-02 坐标。声明为 gcj02/amap/gaode 的源视为已经是目标坐标系，不做二次偏移。
    """
    key = (source or "").strip().lower()
    # 已是 GCJ-02 的源直接透传，重复偏移会让坐标整体再漂 500m
    if key in {"gcj02", "gcj-02", "amap", "gaode"}:
        return LatLng(lat, lng)
    return wgs84_to_gcj02(lat, lng)


def distance_m(a: LatLng, b: LatLng) -> float:
    """球面距离（米），用于跨源对齐时判断两条记录是否同一实体。

    用 haversine 而不是平面近似：跨源记录可能相距几公里到几十公里，
    平面近似在高纬度或长距离上误差可达百分比级别。

    参数：
        a / b：两个 LatLng 坐标。
    返回：
        两点间大圆距离，单位米（地球半径取 6371km）。
    """
    lat1, lng1, lat2, lng2 = map(math.radians, (a.lat, a.lng, b.lat, b.lng))
    dlat, dlng = lat2 - lat1, lng2 - lng1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2) ** 2
    return 2 * 6371000.0 * math.asin(math.sqrt(h))
