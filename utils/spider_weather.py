# -*- Coding:UTF-8 -*- #
"""
@filename:spider_weather.py
@author:skmgt
@time:2026-12-12
@description: 天气数据采集脚本（数据源：UApiPro 查询天气接口）

文档地址：https://uapis.cn/docs/api-reference/get-misc-weather
接口地址：GET https://uapis.cn/api/v1/misc/weather

查询参数：
    city      城市名称，支持中文（北京）和英文（Tokyo），不传时按 IP 自动定位
    adcode    行政区划代码（如 110000），优先级高于 city
    extended  扩展气象字段（体感温度、能见度、气压、紫外线、云量、AQI 及污染物）
    forecast  多天预报（最多 7 天，含最高/最低温、昼夜天气、风向风力、日出日落等）
    hourly    逐小时预报（24 小时）
    minutely  分钟级降水预报
    indices   18 项生活指数
    lang      返回语言：zh（默认）/ en

存储说明：
    weather_data     逐日预报（沿用原表结构，接口未提供的列写 NULL）
    weather_current  实时天气（含 extended 扩展字段、空气质量与官方预警）

字段映射（forecast 项 -> weather_data）：
    date            -> fx_date          temp_max/temp_min -> temp_max/temp_min
    weather_day     -> text_day         weather_night     -> text_night
    wind_dir_day    -> wind_dir_day     wind_dir_night    -> wind_dir_night
    wind_scale_day  -> wind_scale_day   wind_scale_night  -> wind_scale_night
    wind_speed_day  -> wind_speed_day   humidity          -> humidity
    precip          -> precip           uv_index          -> uv_index
    visibility      -> vis              cloud             -> cloud
    sunrise/sunset  -> sunrise/sunset

    接口不返回逐日天气图标代码、月相、风向 360 角度、夜间风速，
    对应列（icon_day/icon_night/moon_*/wind360_*/wind_speed_night）写 NULL。

鉴权说明：
    该接口公开可用，无需 API Key。若已在 UApiPro 登录并希望将用量归属到账号
    （每月免费额度更高、默认 QPS 更高），可设置环境变量 UAPI_KEY，脚本会自动
    以 Authorization: Bearer <key> 方式请求。
"""

import json
import os
import time
from datetime import datetime, timedelta

import mysql.connector
import pytz
import requests
import schedule

# 配置
UAPI_DOC_URL = "https://uapis.cn/docs/api-reference/get-misc-weather"
BASE_URL = "https://uapis.cn/api/v1/misc/weather"
API_KEY = os.getenv("UAPI_KEY", "")  # 可选：未设置时以匿名访客身份调用
CITIES = ["北京", "上海", "广州", "深圳"]
TZ = pytz.timezone("Asia/Shanghai")  # 使用上海时区
REQUEST_TIMEOUT = 15
MAX_RETRIES = 3
UPDATE_INTERVAL_HOURS = 24

# MySQL 配置
db_config = {
    "host": "localhost",
    "user": "root",
    "password": "root",
    "database": "travel_rag",
    "charset": "utf8mb4"
}


def connect_db():
    return mysql.connector.connect(**db_config)


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def to_bool_str(flag):
    """把 Python 布尔值转成接口要求的 true/false 字符串。"""
    return "true" if flag else "false"


def to_int(value):
    """接口部分数值是小数，数据库整数列需要四舍五入。"""
    if value is None or value == "":
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def to_float(value, digits=1):
    if value is None or value == "":
        return None
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


def parse_report_time(value):
    """把 report_time 解析为不带时区的 datetime（接口返回的是北京时间）。"""
    if not value:
        return datetime.now(TZ).replace(tzinfo=None)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
                "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S"):
        try:
            parsed = datetime.strptime(value, fmt)
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone(TZ).replace(tzinfo=None)
            return parsed
        except ValueError:
            continue
    print(f"无法解析时间字段 report_time={value!r}，使用当前时间代替。")
    return datetime.now(TZ).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# 数据采集
# ---------------------------------------------------------------------------

def build_headers():
    headers = {
        "Accept": "application/json",
        "User-Agent": "SmartVoyage-WeatherSpider/1.0",
    }
    if API_KEY:
        headers["Authorization"] = f"Bearer {API_KEY}"
    return headers


def build_params(city, extended=True, forecast=True,
                 hourly=False, minutely=False, indices=False, lang="zh"):
    """按文档拼装查询参数，可选模块默认关闭以节省积分与带宽。"""
    return {
        "city": city,
        "extended": to_bool_str(extended),
        "forecast": to_bool_str(forecast),
        "hourly": to_bool_str(hourly),
        "minutely": to_bool_str(minutely),
        "indices": to_bool_str(indices),
        "lang": lang,
    }


def fetch_weather_data(city, extended=True, forecast=True,
                       hourly=False, minutely=False, indices=False, lang="zh"):
    """调用查询天气接口，返回 JSON 字典；失败返回 None。

    400（参数无效）、404（城市不存在）属于业务错误，不重试；
    其余异常（网络抖动、429 限流、5xx）按次数退避重试。
    """
    params = build_params(city, extended, forecast, hourly, minutely, indices, lang)
    last_error = None

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = requests.get(
                BASE_URL,
                params=params,
                headers=build_headers(),
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code == 200:
                return response.json()

            # 错误响应统一为 {"code": "...", "message": "..."}
            try:
                payload = response.json()
            except ValueError:
                payload = {}
            code = payload.get("code", "")
            message = payload.get("message") or payload.get("error") or response.text[:200]
            print(f"请求 {city} 天气数据失败: HTTP {response.status_code} {code} {message}".strip())

            if response.status_code in (400, 404):
                return None
            last_error = f"HTTP {response.status_code} {code} {message}".strip()
        except requests.RequestException as e:
            last_error = str(e)
            print(f"请求 {city} 天气数据异常（第 {attempt}/{MAX_RETRIES} 次）: {e}")

        if attempt < MAX_RETRIES:
            time.sleep(attempt * 2)

    if last_error:
        print(f"{city} 天气数据获取最终失败: {last_error}")
    return None


# ---------------------------------------------------------------------------
# 数据入库
# ---------------------------------------------------------------------------

def get_latest_update_time(cursor, city):
    cursor.execute("SELECT MAX(update_time) FROM weather_data WHERE city = %s", (city,))
    result = cursor.fetchone()
    return result[0] if result and result[0] else None


def should_update_data(latest_time, force_update=False):
    if force_update:
        return True
    if not latest_time:
        return True
    current_time = datetime.now(TZ).replace(tzinfo=None)
    return (current_time - latest_time).total_seconds() / 3600 >= UPDATE_INTERVAL_HOURS


def store_forecast_data(conn, cursor, city, data):
    """把 forecast 逐日预报写入 weather_data（按 city + fx_date 幂等更新）。"""
    forecast = data.get("forecast") or []
    if not forecast:
        print(f"{city} 响应中没有 forecast 字段，跳过逐日预报存储。")
        return

    city_name = data.get("city") or city
    update_time = parse_report_time(data.get("report_time"))

    insert_query = """
    INSERT INTO weather_data (
        city, fx_date, sunrise, sunset, moonrise, moonset, moon_phase, moon_phase_icon,
        temp_max, temp_min, icon_day, text_day, icon_night, text_night,
        wind360_day, wind_dir_day, wind_scale_day, wind_speed_day,
        wind360_night, wind_dir_night, wind_scale_night, wind_speed_night,
        precip, uv_index, humidity, pressure, vis, cloud, update_time
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON DUPLICATE KEY UPDATE
        sunrise = VALUES(sunrise), sunset = VALUES(sunset),
        temp_max = VALUES(temp_max), temp_min = VALUES(temp_min),
        text_day = VALUES(text_day), text_night = VALUES(text_night),
        wind_dir_day = VALUES(wind_dir_day), wind_scale_day = VALUES(wind_scale_day),
        wind_speed_day = VALUES(wind_speed_day),
        wind_dir_night = VALUES(wind_dir_night), wind_scale_night = VALUES(wind_scale_night),
        precip = VALUES(precip), uv_index = VALUES(uv_index),
        humidity = VALUES(humidity), pressure = VALUES(pressure),
        vis = VALUES(vis), cloud = VALUES(cloud), update_time = VALUES(update_time)
    """

    try:
        for day in forecast:
            try:
                fx_date = datetime.strptime(day["date"], "%Y-%m-%d").date()
            except (KeyError, ValueError):
                print(f"{city} 预报日期无效，跳过: {day}")
                continue

            values = (
                city_name, fx_date,
                day.get("sunrise"), day.get("sunset"),
                None, None, None, None,  # 月升/月落/月相/月相图标：接口未提供
                to_int(day.get("temp_max")), to_int(day.get("temp_min")),
                None, day.get("weather_day"),   # 接口不返回逐日天气图标代码
                None, day.get("weather_night"),
                None, day.get("wind_dir_day"),
                day.get("wind_scale_day"), to_int(day.get("wind_speed_day")),
                None, day.get("wind_dir_night"),
                day.get("wind_scale_night"), None,
                to_float(day.get("precip")), to_int(day.get("uv_index")),
                to_int(day.get("humidity")),
                to_int(data.get("pressure")) if fx_date == datetime.now(TZ).date() else None,
                to_int(day.get("visibility")),
                to_int(day.get("cloud")),
                update_time,
            )
            cursor.execute(insert_query, values)
            print(f"{city} {fx_date} 预报写入/更新成功: {day.get('weather_day')}，影响行数: {cursor.rowcount}")

        conn.commit()
        print(f"{city} 逐日预报事务提交完成，共 {len(forecast)} 天。")
    except mysql.connector.Error as e:
        print(f"{city} 逐日预报数据库错误: {e}")
        conn.rollback()
        print(f"{city} 逐日预报事务回滚。")


def store_current_data(conn, cursor, city, data):
    """把实时天气（含 extended 扩展字段、空气质量与预警）写入 weather_current。"""
    pollutants = data.get("air_pollutants") or {}
    report_time = parse_report_time(data.get("report_time"))
    city_name = data.get("city") or city
    alerts = data.get("alerts")

    insert_query = """
    INSERT INTO weather_current (
        city, province, district, adcode, weather, weather_icon,
        temperature, feels_like, wind_direction, wind_power, humidity,
        visibility, pressure, uv, precipitation, cloud,
        aqi, aqi_level, aqi_category, aqi_primary,
        pm25, pm10, o3, no2, so2, co, alerts, report_time
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
              %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON DUPLICATE KEY UPDATE
        province = VALUES(province), district = VALUES(district), adcode = VALUES(adcode),
        weather = VALUES(weather), weather_icon = VALUES(weather_icon),
        temperature = VALUES(temperature), feels_like = VALUES(feels_like),
        wind_direction = VALUES(wind_direction), wind_power = VALUES(wind_power),
        humidity = VALUES(humidity), visibility = VALUES(visibility),
        pressure = VALUES(pressure), uv = VALUES(uv),
        precipitation = VALUES(precipitation), cloud = VALUES(cloud),
        aqi = VALUES(aqi), aqi_level = VALUES(aqi_level),
        aqi_category = VALUES(aqi_category), aqi_primary = VALUES(aqi_primary),
        pm25 = VALUES(pm25), pm10 = VALUES(pm10), o3 = VALUES(o3),
        no2 = VALUES(no2), so2 = VALUES(so2), co = VALUES(co),
        alerts = VALUES(alerts)
    """

    values = (
        city_name,
        data.get("province"),
        data.get("district"),
        data.get("adcode"),
        data.get("weather"),
        data.get("weather_icon"),
        to_float(data.get("temperature")),
        to_float(data.get("feels_like")),
        data.get("wind_direction"),
        data.get("wind_power"),
        to_int(data.get("humidity")),
        to_float(data.get("visibility")),
        to_float(data.get("pressure")),
        to_float(data.get("uv")),
        to_float(data.get("precipitation")),
        to_int(data.get("cloud")),
        to_int(data.get("aqi")),
        to_int(data.get("aqi_level")),
        data.get("aqi_category"),
        data.get("aqi_primary"),
        to_float(pollutants.get("pm25")),
        to_float(pollutants.get("pm10")),
        to_float(pollutants.get("o3")),
        to_float(pollutants.get("no2")),
        to_float(pollutants.get("so2")),
        to_float(pollutants.get("co"), 2),
        json.dumps(alerts, ensure_ascii=False) if alerts else None,
        report_time,
    )

    try:
        cursor.execute(insert_query, values)
        conn.commit()
        print(f"{city} {report_time} 实时天气写入/更新成功: {data.get('weather')} "
              f"{data.get('temperature')}°C，影响行数: {cursor.rowcount}")
    except mysql.connector.Error as e:
        print(f"{city} 实时天气数据库错误: {e}")
        conn.rollback()
        print(f"{city} 实时天气事务回滚。")


def update_weather(force_update=False):
    """遍历城市，按 24 小时周期判断是否需要刷新天气数据。"""
    conn = connect_db()
    cursor = conn.cursor()

    try:
        for city in CITIES:
            latest_time = get_latest_update_time(cursor, city)
            if not should_update_data(latest_time, force_update):
                print(f"{city} 数据已为最新，无需更新。最新更新时间: {latest_time}")
                continue

            print(f"开始更新 {city} 天气数据...")
            # 只要逐日预报 + 扩展实况，需要生活指数/逐小时时把对应参数置 True
            data = fetch_weather_data(city, extended=True, forecast=True)
            if not data:
                continue

            store_forecast_data(conn, cursor, city, data)
            store_current_data(conn, cursor, city, data)
    finally:
        cursor.close()
        conn.close()


# ---------------------------------------------------------------------------
# 建表与调度
# ---------------------------------------------------------------------------

def ensure_tables():
    """创建天气相关数据表（表已存在时不改动结构）。"""
    with mysql.connector.connect(**db_config) as conn:
        cursor = conn.cursor()
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS weather_data (
            id INT AUTO_INCREMENT PRIMARY KEY,
            city VARCHAR(50) NOT NULL COMMENT '城市名称',
            fx_date DATE NOT NULL COMMENT '预报日期',
            sunrise TIME COMMENT '日出时间',
            sunset TIME COMMENT '日落时间',
            moonrise TIME COMMENT '月升时间',
            moonset TIME COMMENT '月落时间',
            moon_phase VARCHAR(20) COMMENT '月相名称',
            moon_phase_icon VARCHAR(10) COMMENT '月相图标代码',
            temp_max INT COMMENT '最高温度',
            temp_min INT COMMENT '最低温度',
            icon_day VARCHAR(10) COMMENT '白天天气图标代码',
            text_day VARCHAR(20) COMMENT '白天天气描述',
            icon_night VARCHAR(10) COMMENT '夜间天气图标代码',
            text_night VARCHAR(20) COMMENT '夜间天气描述',
            wind360_day INT COMMENT '白天风向360角度',
            wind_dir_day VARCHAR(20) COMMENT '白天风向',
            wind_scale_day VARCHAR(10) COMMENT '白天风力等级',
            wind_speed_day INT COMMENT '白天风速 (km/h)',
            wind360_night INT COMMENT '夜间风向360角度',
            wind_dir_night VARCHAR(20) COMMENT '夜间风向',
            wind_scale_night VARCHAR(10) COMMENT '夜间风力等级',
            wind_speed_night INT COMMENT '夜间风速 (km/h)',
            precip DECIMAL(5,1) COMMENT '降水量 (mm)',
            uv_index INT COMMENT '紫外线指数',
            humidity INT COMMENT '相对湿度 (%)',
            pressure INT COMMENT '大气压强 (hPa)',
            vis INT COMMENT '能见度 (km)',
            cloud INT COMMENT '云量 (%)',
            update_time DATETIME COMMENT '数据更新时间',
            UNIQUE KEY unique_city_date (city, fx_date)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='天气数据表（逐日预报）'
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS weather_current (
            id INT AUTO_INCREMENT PRIMARY KEY,
            city VARCHAR(50) NOT NULL COMMENT '城市名称',
            province VARCHAR(50) COMMENT '省份',
            district VARCHAR(50) COMMENT '区县',
            adcode VARCHAR(20) COMMENT '行政区划代码',
            weather VARCHAR(30) COMMENT '天气现象',
            weather_icon VARCHAR(10) COMMENT '天气图标代码',
            temperature DECIMAL(5,1) COMMENT '当前温度 (°C)',
            feels_like DECIMAL(5,1) COMMENT '体感温度 (°C)',
            wind_direction VARCHAR(20) COMMENT '风向',
            wind_power VARCHAR(20) COMMENT '风力等级',
            humidity INT COMMENT '相对湿度 (%)',
            visibility DECIMAL(5,1) COMMENT '能见度 (km)',
            pressure DECIMAL(7,1) COMMENT '气压 (hPa)',
            uv DECIMAL(4,1) COMMENT '紫外线指数',
            precipitation DECIMAL(5,1) COMMENT '当前降水量 (mm)',
            cloud INT COMMENT '云量 (%)',
            aqi INT COMMENT '空气质量指数',
            aqi_level INT COMMENT 'AQI 等级 1-6',
            aqi_category VARCHAR(20) COMMENT 'AQI 等级描述',
            aqi_primary VARCHAR(20) COMMENT '主要污染物',
            pm25 DECIMAL(6,1) COMMENT 'PM2.5 (μg/m³)',
            pm10 DECIMAL(6,1) COMMENT 'PM10 (μg/m³)',
            o3 DECIMAL(6,1) COMMENT '臭氧 (μg/m³)',
            no2 DECIMAL(6,1) COMMENT '二氧化氮 (μg/m³)',
            so2 DECIMAL(6,1) COMMENT '二氧化硫 (μg/m³)',
            co DECIMAL(5,2) COMMENT '一氧化碳 (mg/m³)',
            alerts TEXT COMMENT '官方气象预警 JSON',
            report_time DATETIME COMMENT '数据更新时间',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP COMMENT '入库时间',
            UNIQUE KEY unique_city_report (city, report_time)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='实时天气表'
        """)
        conn.commit()
        cursor.close()


def setup_scheduler():
    """每天北京时间 01:00 刷新一次天气数据（schedule 使用本机时区）。"""
    schedule.every().day.at("01:00").do(update_weather)
    print("定时任务已启动：每天 01:00（Asia/Shanghai）刷新天气数据。")
    while True:
        schedule.run_pending()
        time.sleep(60)


if __name__ == "__main__":
    ensure_tables()

    # 立即执行一次更新
    update_weather()

    # 启动定时任务
    setup_scheduler()
