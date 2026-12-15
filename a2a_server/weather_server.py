# -*- Coding:UTF-8 -*- #
"""
@filename:weather_server.py
@author:skmgt
@time:2026-12-13
@description: 天气查询 A2A 服务（实时查询，无数据库依赖）

旧版流程是「LLM 生成 SQL → 查 MySQL weather_data 表」。现在改为：
    用户问题 → LLM 提取结构化槽位（城市 / 起始日期 / 天数）
             → 调用天气 MCP → 实时接口返回 → 格式化文本
LLM 只做参数提取，不再接触 SQL，也不再依赖任何天气表。

@description 补充：
    服务职责：接收 A2A 客户端的自然语言天气问题，抽取城市、起始日期和预报天数，
    通过天气 MCP 实时查询后格式化为中文文本，以 A2A 任务产物返回。
    启动方式：在项目根目录执行 `.venv/Scripts/python.exe a2a_server/weather_server.py`
    （或由上层 main.py / app.py 按 AgentCard 名称 WeatherQueryAssistant 路由调用），
    监听 127.0.0.1:5005。
    上下游依赖：
    - 上游：A2A 客户端（Web 前端 / 主控 Agent），传入包含对话历史的文本消息；
    - 大模型：config.Config 中的 OpenAI 兼容接口，仅用于参数抽取；
    - 下游：天气 MCP（http://127.0.0.1:8002/mcp）的 query_weather 工具，
      由它对接 UApiPro 实时天气接口；
    - 工具函数：utils.weather_client.format_weather_text 负责把 MCP 返回格式化成中文文本。
"""
import asyncio
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytz
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from python_a2a import A2AServer, AgentCard, AgentSkill, TaskState, TaskStatus, run_server

# 直接运行本文件时，把项目根目录加入模块搜索路径，保证能导入 config、create_logger、utils
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import Config
from create_logger import logger
from utils.weather_client import format_weather_text

conf = Config()

# 逐日预报最多查 7 天，与下游天气 MCP / 实时接口的预报范围保持一致
MAX_FORECAST_DAYS = 7

# 初始化LLM
llm = ChatOpenAI(
    model=conf.model_name,
    base_url=conf.base_url,
    api_key=conf.api_key,
    temperature=0.1
)

# 从自然语言中提取结构化查询参数；只输出 JSON，避免再生成 SQL
# 模板中的花括号需写成 {{ }} 以转义为 JSON 示例里的字面花括号；
# {current_date} 由 parse_request() 注入当天日期，{conversation} 注入完整对话历史。
parse_prompt = ChatPromptTemplate.from_template(
    """
你是天气查询的参数提取器。根据对话历史和用户问题，提取结构化查询参数。

只输出一个 JSON 对象，不要 Markdown 代码块，也不要任何解释。

输出格式：
- 信息齐全：{{"status": "ok", "city": "北京", "start_date": "2026-12-14", "days": 1}}
- 信息不足：{{"status": "input_required", "message": "请提供要查询的城市和日期。"}}

规则：
- city 必填。用户没有直接说城市时，从对话历史中查找；仍然找不到就返回 input_required。
- 今天是 {current_date}（Asia/Shanghai）。
- “今天”=今天，“明天”=明天，“后天”=后天。
- “未来 N 天 / 接下来 N 天”表示从今天起 N 天。
- 只查一天时 days=1；日期统一用 YYYY-MM-DD。
- 逐日预报最多 7 天，超过 7 天按 7 天处理。
- 如果用户问的内容与天气无关，返回 input_required，并引导用户提供城市和日期。

对话历史：
{conversation}
    """
)


def extract_json(text: str) -> dict:
    """解析模型输出：兼容 Markdown 代码块和前后多余文字。

    参数:
        text：大模型返回的原始文本
    返回:
        解析出的 JSON 对象（字典）
    异常:
        文本不是合法 JSON、或解析结果不是 dict 时抛出 ValueError / JSONDecodeError，
        由调用方 parse_request() 捕获并降级为追问文案
    """
    text = (text or "").strip()
    # 模型有时会套 ```json ... ``` 围栏，先剥掉围栏
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    # 截取第一个 { 到最后一个 }，容忍 JSON 前后夹带解释文字
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        text = text[start:end + 1]
    payload = json.loads(text)
    if not isinstance(payload, dict):
        raise ValueError("模型未返回 JSON 对象")
    return payload


def normalize_date(value: str, current_date: datetime) -> str:
    """兜底处理模型可能残留的中文相对日期。

    参数:
        value：模型输出的 start_date，可能是 YYYY-MM-DD，也可能是“明天”等中文词
        current_date：带 Asia/Shanghai 时区的当前时间，用于换算相对日期
    返回:
        能识别为相对日期时返回 YYYY-MM-DD 字符串；否则原样返回去除首尾空白后的文本
    """
    text = (value or "").strip()
    # 提示词已要求模型换算成具体日期，这里只做兜底，防止“今天/明天”漏网
    offsets = {
        "今天": 0, "今日": 0,
        "明天": 1, "明日": 1,
        "后天": 2,
        "大后天": 3,
    }
    if text in offsets:
        return (current_date.date() + timedelta(days=offsets[text])).isoformat()
    return text


async def get_weather(city: str, start_date: str, days: int) -> str:
    """调用天气 MCP 的实时查询工具。

    参数:
        city：城市名（保留用户说法，如“北京”）
        start_date：起始日期，YYYY-MM-DD
        days：查询天数，已被 parse_request() 限制在 1~7
    返回:
        query_weather 工具返回的原始文本（通常是 JSON 字符串）；
        连接 / 调用失败时返回 {"status":"error","message":...} 的 JSON 文本
    副作用:
        向天气 MCP（127.0.0.1:8002）发起网络请求并写日志
    """
    try:
        # mcp 2.x：streamable_http_client 直接返回 (read, write) 二元组
        # 每次查询新建短连接，避免天气 MCP 重启后长连接失效
        async with streamable_http_client("http://127.0.0.1:8002/mcp") as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                # 工具名与天气 MCP 暴露的 query_weather 对齐，字段名与 MCP 入参保持一致
                result = await session.call_tool(
                    "query_weather",
                    {"city": city, "start_date": start_date, "days": days},
                )
                # MCP 结果的首个文本块即业务 JSON；没有 content 时退化为字符串化整个结果
                text = result.content[0].text if getattr(result, "content", None) else str(result)
                logger.info(f"天气 MCP 返回：{text}")
                return text
    except Exception as e:
        # 天气服务不可用时不抛异常，返回 error JSON 由 handle_task() 统一转成 FAILED 状态
        logger.error(f"连接天气 MCP 失败：{e}")
        return json.dumps(
            {"status": "error", "message": f"天气服务暂时不可用：{e}"},
            ensure_ascii=False,
        )


# Agent卡片定义
# 名字必须保持 WeatherQueryAssistant，main.py / app.py 按这个名字做路由
agent_card = AgentCard(
    name="WeatherQueryAssistant",
    description="实时天气查询助手，直连 UApiPro，无需数据库",
    url="http://localhost:5005",
    version="1.1.0",
    capabilities={"streaming": True, "memory": True},
    skills=[
        AgentSkill(
            name="execute weather query",
            description="实时查询当前天气与未来 7 天预报，支持自然语言输入",
            examples=["北京今天天气", "上海未来 3 天", "成都明天下雨吗"]
        )
    ]
)


# 天气查询服务器类
class WeatherQueryServer(A2AServer):
    """天气查询 A2A 服务器：LLM 抽槽位 → 天气 MCP 实时查询 → 格式化文本

    继承 python_a2a.A2AServer，使用模块级 agent_card 声明服务信息；
    每个请求由 handle_task() 同步处理，内部用 asyncio.run 驱动异步 MCP 客户端。
    """

    def __init__(self):
        """初始化服务器，绑定 AgentCard 并挂载复用的 LLM 与提示词模板"""
        super().__init__(agent_card=agent_card)
        self.llm = llm
        self.parse_prompt = parse_prompt

    def parse_request(self, conversation: str) -> dict:
        """把对话解析成 {status, city, start_date, days} 或追问 JSON。

        参数:
            conversation：A2A 客户端传来的对话历史文本
        返回:
            参数齐全时返回 {"status": "ok", "city": ..., "start_date": ..., "days": ...}；
            信息不足、模型不可用或输出无法解析时返回 {"status": "input_required", "message": ...}
        副作用:
            调用大模型接口并写日志
        """
        # 以 Asia/Shanghai 当天日期注入提示词，并用于相对日期换算
        current_date = datetime.now(pytz.timezone("Asia/Shanghai"))
        try:
            # 用 LCEL 把提示词模板与 LLM 串成调用链
            chain = self.parse_prompt | self.llm
            output = chain.invoke({
                "conversation": conversation,
                "current_date": current_date.strftime("%Y-%m-%d"),
            }).content.strip()
            logger.info(f"LLM 原始参数：{output}")
            payload = extract_json(output)
        except Exception as e:
            # 网络失败、模型返回非 JSON 等异常统一降级为追问，不中断 A2A 对话
            logger.error(f"天气参数解析失败：{e}")
            return {
                "status": "input_required",
                "message": "请提供城市和日期，例如“北京 2026-12-14 天气”。",
            }

        # 模型判定信息不足（或问题与天气无关）时，沿用模型给出的追问文案
        if payload.get("status") == "input_required":
            return {
                "status": "input_required",
                "message": payload.get("message") or "请提供要查询的城市和日期。",
            }

        # 城市是查询必需项；模型偶尔会留下空白，这里再次校验
        city = str(payload.get("city") or "").strip()
        if not city:
            return {"status": "input_required", "message": "请提供要查询的城市，例如“北京”。"}

        # days 可能被模型输出成字符串或非法值：先转 int，失败按 1 天，再夹到 1~7
        try:
            days = int(payload.get("days") or 1)
        except (TypeError, ValueError):
            days = 1
        days = min(max(days, 1), MAX_FORECAST_DAYS)

        # 中文相对日期兜底换算成 YYYY-MM-DD，再交给天气 MCP
        start_date = normalize_date(str(payload.get("start_date") or ""), current_date)
        return {"status": "ok", "city": city, "start_date": start_date, "days": days}

    def handle_task(self, task):
        """处理 A2A 任务：抽取天气参数、调用天气 MCP、回填任务状态

        参数:
            task：python_a2a 的任务对象，task.message 中带有客户端传入的文本内容
        返回:
            回填了 task.status（必要时含 task.artifacts / 追问消息）的同一个 task 对象
        副作用:
            调用大模型与天气 MCP，写日志；根据结果设置 INPUT_REQUIRED / COMPLETED / FAILED
        """
        # 1 提取输入
        content = (task.message or {}).get("content", {})
        conversation = content.get("text", "") if isinstance(content, dict) else ""
        logger.info(f"对话历史及用户问题: {conversation}")

        try:
            # 2 提取结构化参数
            params = self.parse_request(conversation)
            if params["status"] == "input_required":
                # 槽位不全：以 INPUT_REQUIRED 状态把追问发给客户端
                task.status = TaskStatus(
                    state=TaskState.INPUT_REQUIRED,
                    message={"role": "agent", "content": {"text": params["message"]}},
                )
                return task

            # 3 调用实时天气 MCP
            weather_result = asyncio.run(
                get_weather(params["city"], params["start_date"], params["days"])
            )

            # 4 解析并格式化结果
            try:
                response = json.loads(weather_result) if isinstance(weather_result, str) else weather_result
            except json.JSONDecodeError:
                # MCP 返回非 JSON 文本时包装成 error 结构，统一走下方失败分支
                response = {"status": "error", "message": str(weather_result)}
            logger.info(f"天气查询结果: {response}")

            if response.get("status") == "success":
                # 查询成功：交给 weather_client 格式化成中文文本，放入任务 artifact
                task.artifacts = [{"parts": [{"type": "text", "text": format_weather_text(response)}]}]
                task.status = TaskStatus(state=TaskState.COMPLETED)
            elif response.get("status") == "no_data":
                # 日期超出实时预报范围或该城市无数据：引导用户换城市 / 日期
                task.status = TaskStatus(
                    state=TaskState.INPUT_REQUIRED,
                    message={
                        "role": "agent",
                        "content": {
                            "text": response.get("message") or "请提供实时预报范围内的城市和日期。"
                        },
                    },
                )
            else:
                # error / 未知状态统一视为失败，透出上游错误文案
                task.status = TaskStatus(
                    state=TaskState.FAILED,
                    message={
                        "role": "agent",
                        "content": {"text": response.get("message") or "天气查询失败，请稍后重试。"},
                    },
                )
            return task
        except Exception as e:
            # 任意未预期异常都在这里收敛为 FAILED 任务，保证 handle_task 不向外抛错
            logger.error(f"天气查询失败: {str(e)}")
            task.status = TaskStatus(
                state=TaskState.FAILED,
                message={
                    "role": "agent",
                    "content": {"text": f"天气查询失败：{str(e)} 请重试或提供更多细节。"},
                },
            )
            return task


if __name__ == "__main__":
    # 创建并运行服务器
    weather_server = WeatherQueryServer()
    # 启动前在控制台打印服务信息，方便确认 AgentCard 名称与技能描述
    print("\n=== 服务器信息 ===")
    print(f"名称: {weather_server.agent_card.name}")
    print(f"描述: {weather_server.agent_card.description}")
    print("\n技能:")
    for skill in weather_server.agent_card.skills:
        print(f"- {skill.name}: {skill.description}")
    # 运行服务器
    run_server(weather_server, host="127.0.0.1", port=5005)
