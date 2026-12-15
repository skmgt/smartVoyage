# -*- Coding:UTF-8 -*- #
"""实时天气客户端的离线单测：不联网，全部走 mock。

覆盖范围：
    - 日期解析：支持 2026-12-14 / 2026/12/14 / 2026年12月14日，非法表达报错；
    - 单日查询：同时返回当日预报与实时实况；
    - 区间查询：按日期连续返回，并正确标记雨天；
    - 超出预报覆盖范围：返回 no_data + 可用日期列表，而不是抛异常；
    - 天数上限裁剪（MAX_FORECAST_DAYS）、区间部分缺失的提示；
    - 错误处理：城市不存在不重试，网络异常按次重试，空城市名直接报错；
    - 文本格式化：实况行 + 每日行，以及 no_data 时的兜底文案。

运行：
    .venv/Scripts/python.exe -m unittest discover -s test -t . -v
    .venv/Scripts/python.exe -m unittest test.test_weather_client -v

依赖：
    - 标准库 unittest / unittest.mock / json / datetime；
    - requests（被测模块 utils.weather_client 依赖它发请求，本测试用 patch 拦截）；
    - utils.weather_client 模块本身；测试不产生任何真实网络流量。
"""
import json
from datetime import date
from unittest import TestCase
from unittest.mock import patch

import requests

from utils import weather_client
from utils.weather_client import WeatherError, format_weather_text, parse_date, query_weather


def make_forecast() -> dict:
    """构造一份 7 天预报，2026-12-15 为雨天。

    返回结构与 UApiPro 天气接口保持一致（含实况字段 + forecast 数组），
    这样 query_weather 的解析逻辑被完整覆盖；固定日期让断言可预测。
    """
    days = []
    for offset in range(7):
        # 预报从 2026-12-14 开始，逐日递增；只把 offset==1（12-15）设为雨天
        current = date(2026, 12, 14)
        current = current.fromordinal(current.toordinal() + offset)
        rainy = offset == 1
        days.append({
            "date": current.isoformat(),
            # 与 API 一致的中文星期，星期几由 weekday() 映射得到
            "week": "星期" + "一二三四五六日"[current.weekday()],
            "temp_max": 2 if rainy else 3,
            "temp_min": -6 if rainy else -7,
            "weather_day": "小雨" if rainy else "晴",
            "weather_night": "多云" if rainy else "晴",
            "wind_dir_day": "北风",
            "wind_dir_night": "北风",
            "wind_scale_day": "1-3",
            "wind_scale_night": "1-3",
            "humidity": 55 if rainy else 40,
            "precip": 2.5 if rainy else 0,  # 降水量，雨天非零
            "pop": 80 if rainy else 0,  # 降水概率，用于 is_rain 的判定输入
            "cloud": 60,
            "uv_index": 2,
            "sunrise": "07:26",
            "sunset": "16:51",
        })
    return {
        "province": "北京市",
        "city": "北京",
        "adcode": "110000",
        "weather": "晴",
        "weather_icon": "100",
        "temperature": -2,
        "wind_direction": "东北风",
        "wind_power": "4-5",
        "humidity": 26,
        "report_time": "2026-12-14 14:50:00",
        "temp_max": 3,
        "temp_min": -7,
        "feels_like": -9,
        "visibility": 30,
        "pressure": 1035,
        "uv": 4,
        "aqi": 20,
        "aqi_level": 1,
        "aqi_category": "优",
        "aqi_primary": "O3",
        "air_pollutants": {"pm25": 7, "pm10": 11, "o3": 61, "no2": 10, "so2": 3, "co": 0.3},
        "precipitation": 0,
        "cloud": 13,
        "forecast": days,
    }


class FakeResponse:
    """requests.Response 的最小替身：只需 status_code / text / json() 三个接口。"""

    def __init__(self, payload: dict, status_code: int = 200):
        """保存响应体与状态码，并预先序列化出 text 供错误分支使用。"""
        self._payload = payload
        self.status_code = status_code
        # 出错分支会读取 text 拼错误信息，所以这里预先序列化好
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        """返回预置的响应体，避免真实解析开销。"""
        return self._payload


class WeatherClientTest(TestCase):
    """query_weather / parse_date / format_weather_text 的行为契约。

    所有用例都用 patch.object 替换 requests.get，因此不依赖网络与 API Key。
    """

    def test_parse_date_supports_common_formats(self):
        """三种常见日期写法都要解析成同一个 date；自然语言日期必须报错。"""
        self.assertEqual(parse_date("2026-12-14"), date(2026, 12, 14))  # 短横线
        self.assertEqual(parse_date("2026/12/14"), date(2026, 12, 14))  # 斜杠
        self.assertEqual(parse_date("2026年12月14日"), date(2026, 12, 14))  # 中文年月日
        with self.assertRaises(WeatherError):
            # 无法识别的相对日期应显式失败，而不是返回 None 让上层继续用错误日期
            parse_date("下周一")

    def test_query_single_day_returns_current_and_forecast(self):
        """单日查询要同时给出该日预报（data[0]）和实时实况（current）。"""
        # patch requests.get：所有请求都返回同一份假预报
        with patch.object(weather_client.requests, "get", return_value=FakeResponse(make_forecast())):
            result = query_weather("北京", "2026-12-14", 1)

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["city"], "北京")
        self.assertEqual(len(result["data"]), 1)  # 只返回请求的那 1 天
        self.assertEqual(result["data"][0]["fx_date"], "2026-12-14")
        self.assertFalse(result["data"][0]["is_rain"])  # 12-14 是晴天
        self.assertEqual(result["current"]["temperature"], -2)  # 实况温度来自响应顶层
        self.assertTrue(result["source"]["realtime"])  # 标记这次结果包含实时数据

    def test_query_range_marks_rainy_day(self):
        """3 天区间要按日期顺序返回，且只有 12-15 被标记为雨天。"""
        with patch.object(weather_client.requests, "get", return_value=FakeResponse(make_forecast())):
            result = query_weather("北京", "2026-12-14", 3)

        # 顺序必须与请求区间一致，前端才能直接按索引渲染
        self.assertEqual([d["fx_date"] for d in result["data"]],
                         ["2026-12-14", "2026-12-15", "2026-12-16"])
        self.assertTrue(result["data"][1]["is_rain"])

    def test_out_of_range_returns_no_data_with_available_dates(self):
        """请求日期超出 7 天预报时，返回 no_data 并附上可用日期，便于前端回退提示。"""
        with patch.object(weather_client.requests, "get", return_value=FakeResponse(make_forecast())):
            result = query_weather("北京", "2027-01-01", 1)

        self.assertEqual(result["status"], "no_data")  # 不是异常，是可处理的业务状态
        self.assertEqual(result["data"], [])
        self.assertEqual(len(result["available_dates"]), 7)  # 假数据共 7 天
        self.assertIn("2027-01-01", result["message"])  # 提示文案包含用户请求的日期

    def test_days_are_capped_at_seven(self):
        """days 参数超过预报上限时，必须裁剪到 MAX_FORECAST_DAYS，避免越界。"""
        with patch.object(weather_client.requests, "get", return_value=FakeResponse(make_forecast())):
            result = query_weather("北京", "2026-12-14", 30)

        self.assertEqual(len(result["data"]), weather_client.MAX_FORECAST_DAYS)

    def test_partial_range_reports_missing_dates(self):
        """区间只有部分日期在预报内时，仍返回成功，并在 message 里提示缺失日期。"""
        with patch.object(weather_client.requests, "get", return_value=FakeResponse(make_forecast())):
            # 从 12-18 起要 7 天，但预报只到 12-20，实际可得 3 天
            result = query_weather("北京", "2026-12-18", 7)

        self.assertEqual(result["status"], "success")
        self.assertEqual(len(result["data"]), 3)
        self.assertIn("2026-12-21", result["message"])

    def test_city_not_found_raises_without_retry(self):
        """城市不存在的 404 属于参数错误，必须立即抛错且只请求一次。"""
        not_found = FakeResponse({"code": "CITY_NOT_FOUND", "message": "城市不存在"}, 404)
        with patch.object(weather_client.requests, "get", return_value=not_found) as mocked:
            with self.assertRaises(WeatherError):
                query_weather("火星", "2026-12-14", 1)
        self.assertEqual(mocked.call_count, 1)  # 重试只会白白消耗配额

    def test_network_error_is_retried(self):
        """网络异常（连接失败）应自动重试，第二次成功即返回 success。"""
        with patch.object(weather_client.requests, "get",
                          side_effect=[requests.ConnectionError("boom"), FakeResponse(make_forecast())]) as mocked, \
                patch("utils.weather_client.time.sleep"):
            # 同时 patch time.sleep，避免重试等待拖慢测试
            result = query_weather("北京", "2026-12-14", 1)

        self.assertEqual(result["status"], "success")
        self.assertEqual(mocked.call_count, 2)  # 第一次失败 + 第二次成功

    def test_empty_city_raises(self):
        """城市名为空白时应在发请求前就报错，避免无意义的网络调用。"""
        with self.assertRaises(WeatherError):
            query_weather("  ", "2026-12-14", 1)

    def test_format_text_contains_current_and_daily_lines(self):
        """格式化文本要同时包含实况段、每日预报行、雨天描述与数据来源。"""
        with patch.object(weather_client.requests, "get", return_value=FakeResponse(make_forecast())):
            result = query_weather("北京", "2026-12-14", 2)
        text = format_weather_text(result)

        self.assertIn("当前实况", text)  # 实况段标题
        self.assertIn("2026-12-14", text)  # 日期行
        self.assertIn("小雨", text)  # 12-15 的天气描述
        self.assertIn("UApiPro", text)  # 数据来源署名

    def test_format_text_returns_message_for_no_data(self):
        """no_data 状态下，格式化函数直接返回 message，不能输出半截内容。"""
        self.assertIn("只覆盖", format_weather_text({
            "status": "no_data",
            "message": "实时预报只覆盖 2026-12-14 ~ 2026-12-20。",
        }))
