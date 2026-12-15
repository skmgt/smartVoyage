# -*- Coding:UTF-8 -*- #
"""
@filename:mcp_weather_server.py
@author:skmgt
@time:2026-12-13
@description: 天气 MCP 服务（实时查询，无数据库依赖）

历史版本通过 LLM 生成 SQL 再查 MySQL 的 weather_data 表。现在改为
直接调用 UApiPro 实时天气接口，工具参数也从 SQL 换成了结构化的
city / start_date / days，避免把 SQL 注入面暴露给模型。

启动方式：
    python mcp_server/mcp_weather_server.py
    以 streamable-http 传输监听 http://127.0.0.1:8002/mcp （端口 8002）。

对外提供的 MCP 工具：
    query_weather(city, start_date, days) -> JSON 字符串

外部依赖与上下游：
    下游接口：UApiPro 天气 API，封装在 utils/weather_client.query_weather()，
              该封装抛出的 WeatherError 在这里翻译成 {"status":"error"} 返回；
    上游调用：SmartVoyage 主对话流程 / LLM 通过 MCP 客户端调用本服务，
              拿到的 JSON 直接进上下文，故异常也必须转成 JSON 而不是抛出；
    本服务不依赖数据库、不读写本地数据文件。
"""
import json
import sys
from pathlib import Path

from mcp.server.mcpserver import MCPServer

# 直接运行本文件时，把项目根目录加入模块搜索路径，保证能导入 utils
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from create_logger import logger
from utils.weather_client import WeatherError, query_weather as query_realtime_weather


def create_weather_mcp_server():
    """创建并启动天气 MCP 服务器（streamable HTTP，端口 8002）

    内部完成三件事：实例化 MCPServer、注册 query_weather 工具、
    用 run() 阻塞式启动监听（本函数不返回，除非启动失败被 except 捕获）。

    副作用：写日志、向 stdout 打印访问地址、占用 127.0.0.1:8002。
    """
    # 创建 MCPServer 实例（mcp 2.x 中 FastMCP 已更名为 MCPServer）
    # log_level="ERROR"：只保留错误日志，避免 MCP 框架的调试输出污染工具返回
    weather_mcp = MCPServer(
        name="WeatherTools",
        instructions=(
            "实时天气查询工具，直连 UApiPro，无需数据库。"
            "支持查询当前实况与未来 7 天逐日预报。"
        ),
        log_level="ERROR",
    )

    @weather_mcp.tool(
        name="query_weather",
        description=(
            "实时查询城市天气，返回当前实况和逐日预报 JSON。"
            "city 为城市名（如 北京）；start_date 为 YYYY-MM-DD，留空表示今天；"
            "days 为查询天数，1-7，默认 1。"
        ),
    )
    def query_weather(city: str, start_date: str = "", days: int = 1) -> str:
        """实时天气查询工具的实现体

        参数：
            city       ：城市中文名，如 "北京"（直接透传给 UApiPro）
            start_date ：YYYY-MM-DD，空串表示从今天开始
            days       ：查询天数，1-7，越界由 utils 侧裁剪
        返回：JSON 字符串。成功时是 utils.weather_client 的原始结构
             （当前实况 + 逐日预报）；失败时是 {"status":"error","message":...}。
        副作用：写 info/error 日志，并发起一次外部 HTTP 请求。

        这里不抛异常：MCP 工具抛出会让客户端收到协议级错误、打断会话，
        因此统一降级为 JSON 错误体，让模型自己向用户解释。
        """
        logger.info(f"实时天气查询: city={city} start_date={start_date or 'today'} days={days}")
        try:
            result = query_realtime_weather(city, target_date=start_date or None, days=days)
        except WeatherError as exc:
            # 业务层异常（Key 失效 / 城市无法识别 / 接口限流），信息本身就是给用户看的
            logger.error(f"天气查询失败: {exc}")
            return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
        except Exception as exc:  # 工具层兜底，避免异常把 MCP 会话打断
            logger.error(f"天气查询异常: {type(exc).__name__}: {exc}")
            return json.dumps(
                {"status": "error", "message": f"天气查询异常：{exc}"},
                ensure_ascii=False,
            )
        return json.dumps(result, ensure_ascii=False)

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
