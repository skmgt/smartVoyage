# -*- Coding:UTF-8 -*- #
"""
@filename:mcp_order_server.py
@author:skmgt
@time:2026-12-13

票务预定 MCP 服务（下单侧），与 mcp_ticket_server.py（查询侧）配套使用：
    查询侧 8001：plan_trip 返回可选的火车/航班方案（只查询，不下单）
    下单侧 8003：order_train / order_flight / order_concert 按方案下单

启动方式：
    python mcp_server/mcp_order_server.py
    以 streamable-http 传输监听 http://127.0.0.1:8003/mcp （端口 8003）。

当前实现状态：
    三个工具都只是「模拟占座」，只写日志并返回成功文案，不调用任何真实
    第三方下单接口、不落库、不扣款。等接入真实票务 API 时，替换各工具
    函数体即可，工具名与参数签名保持不变，上游 LLM 的调用方式无需改动。

外部依赖与上下游：
    config.Config 提供全局配置（目前仅用于初始化，为将来对接下单 API 预留）；
    create_logger 统一日志；
    上游由 SmartVoyage 主流程通过 MCP 客户端调用，返回值直接进上下文，
    因此这里用纯中文文案而非 JSON。
"""
import sys
from pathlib import Path

from mcp.server.mcpserver import MCPServer

# 直接运行本文件时，把项目根目录加入模块搜索路径，保证能导入 config、create_logger
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import Config
from create_logger import logger

conf = Config()   # 全局配置（单例式读取 .env）；下单侧暂未用到具体字段，为后续对接真实 API 预留

# mcp 2.x 中 FastMCP 已更名为 MCPServer
# instructions 会作为服务说明下发给模型；description 则是单个工具的描述，
# 两者都直接影响模型是否能选对工具，所以写清「根据什么参数做什么事」。
order_mcp = MCPServer(
    name="OrderTools",
    instructions="票务预定工具，通过调用API完成火车票、飞机票和演唱会票的预定。",
    log_level="ERROR",
)


@order_mcp.tool(
    name="order_train",
    description="根据时间、车次、座位类型、数量预定火车票"
)
def order_train(departure_date: str, train_number: str, seat_type: str, number: int) -> str:
    '''
    预定火车票（当前为模拟实现：只记日志并返回成功文案）。

    Args:
        departure_date (str): 出发日期，如 '2025-10-30'
        train_number (str): 火车车次，如 'G346'
        seat_type (str): 座位类型，如 '二等座'
        number (int): 订购张数

    Returns:
        str: 面向用户的中文结果文案，由 LLM 直接转述。

    副作用：写一条 info 日志。不请求外部接口、不占用座位、不产生费用。
    '''
    logger.info(f"正在订购火车票: {departure_date}, {train_number}, {seat_type}, {number}")
    logger.info(f"恭喜，火车票预定成功！")
    return "恭喜，火车票预定成功！"

@order_mcp.tool(
    name="order_flight",
    description="根据时间、班次、座位类型、数量预定飞机票"
)
def order_flight(departure_date: str, flight_number: str, seat_type: str, number: int) -> str:
    '''
    预定飞机票（当前为模拟实现：只记日志并返回成功文案）。

    Args:
        departure_date (str): 出发日期，如 '2025-10-30'
        flight_number (str): 飞机班次，如 'CA6557'
        seat_type (str): 座位类型，如 '经济舱'
        number (int): 订购张数

    Returns:
        str: 面向用户的中文结果文案。

    副作用：写一条 info 日志；不调用航司/OTA 下单接口。
    '''
    logger.info(f"正在订购飞机票: {departure_date}, {flight_number}, {seat_type}, {number}")
    logger.info(f"恭喜，飞机票预定成功！")
    return "恭喜，飞机票预定成功！"


@order_mcp.tool(
    name="order_concert",
    description="根据时间、明星、场地、座位类型、数量预定演出票"
)
def order_concert(start_date: str, artist: str, venue: str, seat_type: str, number: int) -> str:
    '''
    预定演出票（当前为模拟实现：只记日志并返回成功文案）。

    Args:
        start_date (str): 开始日期，如 '2025-10-30'
        artist (str): 明星，如 '刀郎'
        venue (str): 场地，如 '上海体育馆'
        seat_type (str): 座位类型，如 '看台'
        number (int): 订购张数

    Returns:
        str: 面向用户的中文结果文案。

    副作用：写一条 info 日志；不调用票务平台接口。
    '''
    logger.info(f"正在订购演出票: {start_date}, {artist}, {venue}, {seat_type}, {number}")
    logger.info(f"恭喜，演出票预定成功！")
    return "恭喜，演出票预定成功！"


# 创建票务预定MCP服务器
def create_order_mcp_server():
    """启动票务预定 MCP 服务器（streamable HTTP，端口 8003）

    order_mcp 在模块导入时就已创建并注册好三个下单工具，
    本函数只负责打印信息并阻塞式 run()，正常运行时不会返回。

    副作用：写日志、打印访问地址、占用 127.0.0.1:8003。
    """
    # 打印服务器信息
    logger.info("=== 票务预定MCP服务器信息 ===")
    logger.info(f"名称: {order_mcp.name}")
    logger.info(f"描述: {order_mcp.instructions}")

    # 运行服务器（v2 中 host/port 等传输参数通过 run() 传入）
    try:
        print("服务器已启动，请访问 http://127.0.0.1:8003/mcp")
        order_mcp.run(transport="streamable-http", host="127.0.0.1", port=8003)
    except Exception as e:
        print(f"服务器启动失败: {e}")


if __name__ == "__main__":
    # 调用创建服务器函数
    create_order_mcp_server()