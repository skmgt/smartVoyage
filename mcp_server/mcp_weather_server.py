# -*- Coding:UTF-8 -*- #
"""
@filename:mcp_weather_server.py
@author:skmgt
@time:2026-12-13
"""
import json
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import mysql.connector
from mcp.server.mcpserver import MCPServer

# 直接运行本文件时，把项目根目录加入模块搜索路径，保证能导入 config / create_logger / utils
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import Config
from create_logger import logger
from utils.format import DateEncoder, default_encoder

conf = Config()


def ensure_read_only(sql: str) -> None:
    """只允许只读查询，避免通过工具执行写操作或破坏性语句。"""
    statement = sql.strip().lstrip("(").strip()
    if not statement.upper().startswith(("SELECT", "WITH")):
        raise ValueError("仅允许执行 SELECT / WITH 查询语句。")
    if ";" in statement.rstrip(";"):
        raise ValueError("一次只能执行一条 SQL 语句。")


# 天气服务类
class WeatherService:  # 定义天气服务类，封装数据库操作逻辑
    def __init__(self):
        # 连接数据库
        # autocommit 避免长连接停留在 REPEATABLE READ 旧快照里，看不到新写入的数据
        self.conn = mysql.connector.connect(
            host=conf.host,
            user=conf.user,
            password=conf.password,
            database=conf.database,
            charset="utf8mb4",
            autocommit=True,
        )

    # 定义执行SQL查询方法，输入SQL字符串，返回JSON字符串
    def execute_query(self, sql: str) -> str:
        try:
            ensure_read_only(sql)  # 拒绝 UPDATE/DELETE/DROP 等写操作
            self.conn.ping(reconnect=True, attempts=3, delay=2)  # 空闲断连后自动重连
            cursor = self.conn.cursor(dictionary=True)
            cursor.execute(sql)
            results = cursor.fetchall()
            cursor.close()
            # 格式化结果
            for result in results:  # 遍历每个结果字典
                for key, value in result.items():
                    if isinstance(value, (date, datetime, timedelta, Decimal)):  # 检查值是否为特殊类型
                        result[key] = default_encoder(value)  # 使用自定义编码器格式化该值
            # 序列化为JSON，如果有结果返回success，否则no_data；使用DateEncoder，非ASCII不转义
            return json.dumps({"status": "success", "data": results} if results else {"status": "no_data", "message": "未找到天气数据，请确认城市和日期。"}, cls=DateEncoder, ensure_ascii=False)
        except Exception as e:
            logger.error(f"天气查询错误: {str(e)}")
            # 返回错误JSON响应
            return json.dumps({"status": "error", "message": str(e)}, ensure_ascii=False)

# 创建天气MCP服务器
def create_weather_mcp_server():
    # 创建 MCPServer 实例（mcp 2.x 中 FastMCP 已更名为 MCPServer）
    weather_mcp = MCPServer(
        name="WeatherTools",
        instructions="天气查询工具，基于 weather_data 表。",
        log_level="ERROR",
    )

    # 实例化天气服务对象
    service = WeatherService()

    @weather_mcp.tool(
        name="query_weather",
        description="查询天气数据，输入 SQL，如 'SELECT * FROM weather_data WHERE city = \"北京\" AND fx_date = \"2025-07-30\"'"
    )
    def query_weather(sql: str) -> str:
        logger.info(f"执行天气查询: {sql}")
        return service.execute_query(sql)

    # 打印服务器信息
    logger.info("=== 天气MCP服务器信息 ===")
    logger.info(f"名称: {weather_mcp.name}")
    logger.info(f"描述: {weather_mcp.instructions}")

    # 运行服务器（v2 中 host/port 等传输参数通过 run() 传入）
    try:
        print("服务器已启动，请访问 http://127.0.0.1:8002/mcp")
        weather_mcp.run(transport="streamable-http", host="127.0.0.1", port=8002)
    except Exception as e:
        logger.error(f"服务器启动失败: {e}")
        print(f"服务器启动失败: {e}")


if __name__ == "__main__":
    create_weather_mcp_server()
