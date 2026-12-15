# -*- Coding:UTF-8 -*- #
"""
@filename:app.py
@author:skmgt
@time:2026-12-13
@description: SmartVoyage 旅行助手 Web 入口（FastAPI + HTML/原生 JS，替代 Streamlit）。

启动方式：
    .venv/Scripts/python.exe app.py
    # 或
    .venv/Scripts/uvicorn.exe app:app --host 127.0.0.1 --port 8501

然后浏览器访问：
    http://127.0.0.1:8501

说明：
    - 页面与静态资源位于 web/ 目录；
    - 对话逻辑复用 main.py 中的意图识别与 A2A 智能体调用；
    - 缺少 langchain-openai / python-a2a 等依赖时，页面仍可打开，
      接口会返回明确的“后端未就绪”提示。
"""
import argparse
import importlib.util
import json
import os
import re
import sys
import threading
from datetime import date, datetime
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
import uvicorn

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(BASE_DIR)
WEB_DIR = os.path.join(BASE_DIR, "web")
STATIC_DIR = os.path.join(WEB_DIR, "static")

# 保证 `import main` 与 `from SmartVoyage.config import Config` 都能正常工作
for _path in (PROJECT_DIR, BASE_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

# 规划引擎只依赖 pydantic 和本地种子数据，不依赖 LLM / 外部 API
from planner import (  # noqa: E402
    DayWeather,
    IntercityPlan,
    Itinerary,
    ItineraryPlanner,
    ItineraryReplanner,
    TripRequest,
)
from planner.formatting import itinerary_to_text  # noqa: E402
from planner.export import export_itinerary, safe_filename  # noqa: E402
from planner.wizard import (  # noqa: E402
    SLOT_ORDER,
    TOTAL_STEPS,
    WizardSession,
    build_question,
    display_value,
    looks_like_trip_request,
    parse_answer,
    prefill_from_message,
    to_trip_request,
)

HOST = "127.0.0.1"
PORT = 8501
MAX_MESSAGE_LENGTH = 2000
LLM_CONFIG_HINT = (
    "请把 .env.example 复制为 .env，填写 DASHSCOPE_API_KEY 后重启 app.py。"
)

# Agent Card 兜底数据：即使 Agent 服务未启动，页面也能完整展示网络拓扑
AGENTS = [
    {
        "id": "WeatherQueryAssistant",
        "name": "WeatherQueryAssistant",
        "title": "天气查询",
        "description": "实时天气查询助手，直连 UApiPro，无需数据库",
        "url": "http://localhost:5005",
        "version": "1.1.0",
        "gate": 5005,
        "tone": "teal",
        "status": "online",
        "skills": [
            {
                "name": "execute weather query",
                "description": "实时查询当前天气与未来 7 天预报，支持自然语言输入",
            }
        ],
        "examples": ["北京今天天气", "上海未来 3 天", "成都明天下雨吗"],
    },
    {
        "id": "TicketQueryAssistant",
        "name": "TicketQueryAssistant",
        "title": "票务查询",
        "description": "基于 12306 与飞常准的火车票、机票查询助手",
        "url": "http://localhost:5006",
        "version": "1.1.0",
        "gate": 5006,
        "tone": "amber",
        "status": "online",
        "skills": [
            {
                "name": "execute ticket query",
                "description": "查询火车票、机票余票与票价，直达无票时自动给出中转换乘方案",
            }
        ],
        "examples": ["火车票 北京 上海 2026-12-20", "机票 北京 上海 2026-12-21", "明天北京到上海最便宜的高铁"],
    },
    {
        "id": "TicketOrderAssistant",
        "name": "TicketOrderAssistant",
        "title": "票务预订",
        "description": "票务预订（开发中）：MCP 预订接口尚未接入",
        "url": "http://localhost:5007",
        "version": "1.0.4",
        "gate": 5007,
        "tone": "violet",
        "status": "planned",
        "skills": [
            {
                "name": "execute ticket order",
                "description": "根据余票信息执行火车票、机票、演出票预订",
            }
        ],
        "examples": ["订 1 张周六北京到上海的高铁票", "订 2 张去上海的机票"],
    },
]

_engine = None
_engine_error = None
_engine_lock = None
_chat_lock = None
_planner = None
_replanner = None

# 多轮向导会话：session_id → WizardSession（单进程内存即可，本地单用户场景）
_TRIP_SESSIONS: dict[str, WizardSession] = {}
# 已生成行程：itinerary_id → Itinerary，下载接口按 id 取
_TRIP_ITINERARIES: dict = {}
_trip_lock = threading.Lock()


def _init_locks():
    """延迟创建线程锁，避免模块导入时就产生额外状态。"""
    global _engine_lock, _chat_lock
    if _engine_lock is None:
        import threading

        _engine_lock = threading.Lock()
        _chat_lock = threading.Lock()


def _skip_agent_card_fetch():
    """跳过初始化时对 Agent Card 的网络探测。

    python-a2a 的 A2AClient 构造时会依次请求 3 个 well-known 地址；
    三个 Agent 未启动时，每次连接失败需要等待数秒，页面会被拖慢 40 秒以上。
    这里直接返回占位卡片，真正的任务请求仍然走正常网络。
    """
    try:
        from python_a2a import A2AClient, AgentCard

        if getattr(A2AClient, "_smartvoyage_patched", False):
            return

        def _fetch_agent_card(self):
            """占位实现：不发起网络探测，直接返回最小可用卡片。"""
            return AgentCard(
                name="Unknown Agent",
                description="Agent card not available",
                url=self.endpoint_url,
                version="unknown",
            )

        A2AClient._fetch_agent_card = _fetch_agent_card
        A2AClient._smartvoyage_patched = True
    except Exception:
        pass


def get_engine():
    """懒加载 main.py 中的对话引擎，缺失依赖时记录错误而不阻塞页面。"""
    global _engine, _engine_error
    _init_locks()
    with _engine_lock:
        if _engine is not None or _engine_error is not None:
            return _engine
        try:
            import main as engine

            _skip_agent_card_fetch()
            engine.initialize_system()
            _engine = engine
        except Exception as exc:  # 依赖缺失、LLM 配置错误等
            _engine_error = f"{type(exc).__name__}: {exc}"
    return _engine


def get_planner():
    """懒加载规划引擎；只读本地 POI 种子库，不需要 LLM。"""
    global _planner
    if _planner is None:
        _planner = ItineraryPlanner()
    return _planner


def get_replanner():
    """懒加载局部重规划器。"""
    global _replanner
    if _replanner is None:
        _replanner = ItineraryReplanner()
    return _replanner


def _dependencies_ready():
    """只检查依赖是否存在，不导入；避免页面首次加载时等待 langchain 初始化。"""
    missing = [
        name
        for name in ("langchain_openai", "python_a2a")
        if importlib.util.find_spec(name) is None
    ]
    return not missing, missing


def llm_config_status():
    """检查 LLM Key 是否已通过环境变量或 .env 配置。"""
    try:
        from config import Config

        conf = Config()
    except Exception as exc:
        return False, f"读取 config.py 失败：{type(exc).__name__}: {exc}"

    if not conf.api_key_configured:
        return False, "尚未配置有效的 LLM API Key"
    return True, None


def backend_status():
    """汇总对话后端可用性，供前端决定是否显示“后端受限”提示。

    只做轻量检查：已初始化 → 看缓存的错误；未初始化 → 查依赖与 Key，
    不会触发 langchain / python-a2a 的导入，避免页面首次加载被拖慢。
    """
    if _engine is not None:
        return {"ready": True, "error": None}
    if _engine_error is not None:
        return {"ready": False, "error": _engine_error}

    ready, missing = _dependencies_ready()
    if not ready:
        return {"ready": False, "error": f"缺少依赖: {', '.join(missing)}"}

    configured, config_error = llm_config_status()
    if not configured:
        return {"ready": False, "error": config_error}
    return {"ready": True, "error": None}


def agent_cards():
    """已初始化时读取真实 AgentNetwork 的卡片，否则使用兜底数据。"""
    engine = _engine
    if engine is None:
        return AGENTS

    cards = []
    for item in AGENTS:
        card = dict(item)
        # 未开发的模块只展示静态说明，不使用占位 AgentCard 覆盖
        if item.get("status") == "planned":
            cards.append(card)
            continue
        try:
            network = engine.agent_network
            agent_card = network.get_agent_card(item["id"])

            description = getattr(agent_card, "description", "") or ""
            if description and description != "Agent card not available":
                card["description"] = description

            version = getattr(agent_card, "version", "") or ""
            if version and version != "unknown":
                card["version"] = version

            skills = getattr(agent_card, "skills", None) or []
            if skills:
                card["skills"] = [
                    {
                        "name": getattr(skill, "name", ""),
                        "description": getattr(skill, "description", ""),
                    }
                    for skill in skills
                ]
        except Exception:
            pass
        cards.append(card)
    return cards


def reset_conversation():
    """清空 main.py 中的全局会话状态；未初始化时直接返回成功。"""
    # 向导会话与已生成行程一并清掉，避免旧会话继续被下载
    with _trip_lock:
        _TRIP_SESSIONS.clear()
        _TRIP_ITINERARIES.clear()

    engine = _engine
    if engine is None:
        return True
    _init_locks()
    with _chat_lock:
        engine.messages.clear()
        engine.conversation_history = ""
    return True


# 追问选项标记：main.py 会把它追加在回复末尾，这里解析成前端按钮
_OPTIONS_RE = re.compile(r"\[\[options:\s*([^\]]+?)\s*\]\]")


def split_options(text):
    """从回复文本里剥离选项标记，返回 (纯文本, 选项列表)，选项自动去重"""
    text = text or ""
    options = []
    for match in _OPTIONS_RE.finditer(text):
        for item in match.group(1).split("|"):
            item = item.strip()
            if item and item not in options:
                options.append(item)
    return _OPTIONS_RE.sub("", text).strip(), options


# 偏好追问标记：形如 [[ask: {"title": "...", "options": [...]}]]
# 前端据它渲染「选项 + 其他」弹框，比单纯几个按钮更好用。
# JSON 里的选项对象自带 }，不能用非贪婪正则截取，改用 raw_decode 精确读取。
_ASK_PREFIX = "[[ask:"


def split_ask(text):
    """剥离追问标记，返回 (纯文本, 问题字典或 None)"""
    text = text or ""
    start = text.find(_ASK_PREFIX)
    if start == -1:
        return text, None

    body = text[start + len(_ASK_PREFIX):].lstrip()
    try:
        ask, end = json.JSONDecoder().raw_decode(body)
    except ValueError:
        return text, None

    rest = body[end:]
    close = rest.find("]]")
    if close == -1 or not isinstance(ask, dict):
        return text, None
    cleaned = (text[:start] + rest[close + 2:]).strip()
    return cleaned, ask


def run_chat(message):
    """调用 main.py 的对话主流程，返回 (助手回复文本, 可点击选项, 追问弹框)"""
    engine = get_engine()
    if engine is None:
        raise RuntimeError(_engine_error or "对话引擎未初始化")

    _init_locks()
    with _chat_lock:
        before = len(engine.messages)
        engine.process_user_input(message)
        if len(engine.messages) <= before:
            return "（未获取到回复内容）", [], None
        raw = engine.messages[-1]["content"]
        reply, options = split_options(raw)
        reply, ask = split_ask(reply)
        if reply != raw:
            engine.messages[-1]["content"] = reply      # 历史里只存干净文本
        if not reply.strip():
            reply = "（模型没有返回内容，请再发一次或换个说法试试）"
        return reply, options, ask


# ---------------------------------------------------------------- 多轮行程向导

def _create_trip_session() -> WizardSession:
    """创建并登记一个向导会话，返回会话对象。"""
    session = WizardSession()
    with _trip_lock:
        _TRIP_SESSIONS[session.id] = session
    return session


def _fetch_weather(city: str, start_date: date, days: int):
    """向天气 MCP（8002）取逐日预报，失败时返回空列表。

    规划引擎本身不依赖天气，拿不到就按普通日调度；
    这里只做「锦上添花」，绝不能让天气服务不可用拖垮出方案。
    """
    import socket

    # 先做端口预检：MCP 客户端没有独立的短超时，服务没起时会等很久
    probe = socket.socket()
    probe.settimeout(0.3)
    try:
        if probe.connect_ex(("127.0.0.1", 8002)) != 0:
            return []
    finally:
        probe.close()

    try:
        import asyncio

        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        async def _call():
            """在独立事件循环里调用一次 query_weather。"""
            async with streamable_http_client("http://127.0.0.1:8002/mcp") as (read, write):
                async with ClientSession(read, write) as mcp_session:
                    await mcp_session.initialize()
                    result = await mcp_session.call_tool(
                        "query_weather",
                        {"city": city, "start_date": start_date.isoformat(), "days": days},
                    )
                    return json.loads(result.content[0].text)

        payload = asyncio.run(_call())
    except Exception:
        # 天气属于增强信息，任何异常都静默降级
        return []

    if payload.get("status") != "success":
        return []

    weather = []
    for item in payload.get("data") or []:
        fx_date = item.get("fx_date")
        if not fx_date:
            continue
        try:
            weather.append(
                DayWeather(
                    date=date.fromisoformat(fx_date),
                    condition=item.get("text_day") or "晴",
                    is_rain=bool(item.get("is_rain")),
                    temp_high=item.get("temp_max"),
                    temp_low=item.get("temp_min"),
                    source="UApiPro",
                )
            )
        except (ValueError, TypeError):
            continue
    return weather


def _trip_summary(itinerary) -> str:
    """聊天里的开场结论。

    完整安排由前端预览卡片渲染（逐日时间轴 + 预算 + 校验），
    这里只给一句结论，避免同一份内容在气泡和卡片里重复出现。
    """
    budget = itinerary.budget
    metrics = itinerary.metrics

    lines = [
        f"### {itinerary.city} {itinerary.days} 天方案已生成",
        f"{itinerary.start_date.isoformat()} ~ {itinerary.end_date.isoformat()} · "
        f"{itinerary.request.travelers} 人 · 合计 ¥{budget.total:,.0f}（人均 ¥{budget.per_person:,.0f}）· "
        f"{metrics.total_sights} 个景点",
        "完整安排见下方预览；想带走的话也可以下载 Word / PDF。",
    ]

    if metrics.must_visit_missing:
        lines.append(f"注意：没排进必去项 {'、'.join(metrics.must_visit_missing)}。")

    return "\n\n".join(lines)


def _finalize_trip(session: WizardSession) -> dict:
    """槽位填满后生成行程，并把对象登记到下载表。"""
    request = to_trip_request(session)

    # 先拉天气再做规划：雨天会自动把室外景点换成室内景点
    weather = _fetch_weather(request.city, request.start_date, request.days)
    itinerary = get_planner().plan(request, weather=weather)

    with _trip_lock:
        _TRIP_ITINERARIES[itinerary.id] = itinerary
    session.itinerary = itinerary

    return {
        "session_id": session.id,
        "done": True,
        "step": TOTAL_STEPS,
        "total": TOTAL_STEPS,
        "question": None,
        "summary": {key: display_value(key, value) for key, value in session.answers.items()},
        "reply": _trip_summary(itinerary),
        "itinerary": itinerary.to_dict(),
        "text": itinerary_to_text(itinerary),
        "downloads": {
            "docx": f"/api/trip/download/{itinerary.id}/docx",
            "pdf": f"/api/trip/download/{itinerary.id}/pdf",
        },
        "weather_days": len(weather),
    }



class ChatRequest(BaseModel):
    """对话接口请求体：只接受一条用户消息。"""

    message: str = ""


class TripAnswerRequest(BaseModel):
    """向导单步回答：会话 id + 用户回答，slot 为空表示由后端决定当前问题。"""

    session_id: str = Field(min_length=1)
    message: str = ""
    # 卡片点选时带上槽位名，避免后端把它解析到别的槽位
    slot: str | None = None


class WeatherInput(BaseModel):
    """规划接口里的逐日天气槽位，由天气 MCP 结果或前端手工填入。"""

    date: date
    condition: str = "晴"
    is_rain: bool = False
    temp_high: float | None = None
    temp_low: float | None = None


class PlanRequest(BaseModel):
    """结构化规划请求。前端或槽位状态机填好这些字段后调用 /api/plan。"""

    city: str = Field(min_length=1)
    start_date: date
    days: int = Field(default=3, ge=1, le=7)
    budget: float | None = Field(default=None, gt=0)
    travelers: int = Field(default=1, ge=1, le=10)
    preferences: list[str] = Field(default_factory=list)
    must_visit: list[str] = Field(default_factory=list)
    pace: Literal["relaxed", "normal", "packed"] = "normal"
    lodging_level: Literal["budget", "comfort", "premium"] = "comfort"
    meal_level: Literal["budget", "comfort", "premium"] = "comfort"
    daily_start: str = "09:00"
    daily_end: str = "21:00"
    arrival_time: datetime | None = None
    departure_time: datetime | None = None
    intercity_cost: float = 0
    intercity_summary: str = ""
    weather: list[WeatherInput] = Field(default_factory=list)


class ReplanRequest(BaseModel):
    """局部重规划请求：整份行程 + 被替换/替换后的 POI id。"""

    itinerary: dict
    old_poi_id: str
    new_poi_id: str


class AlternativesRequest(BaseModel):
    """备选景点请求：整份行程 + 目标 POI id + 返回数量上限。"""

    itinerary: dict
    poi_id: str
    limit: int = Field(default=3, ge=1, le=10)


app = FastAPI(
    title="SmartVoyage",
    description="基于 A2A 的旅行智能助手 Web 接口",
    version="2.0",
    docs_url="/api/docs",
    redoc_url=None,
)


@app.middleware("http")
async def static_no_cache(request: Request, call_next):
    """静态资源每次都回源校验，避免改完 CSS/JS 后浏览器仍用旧缓存。"""
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(_request: Request, _exc: RequestValidationError):
    """把 FastAPI 默认的 422 校验错误统一成前端可读的 400 JSON。"""
    return JSONResponse(
        status_code=400,
        content={"error": "请求参数不合法", "detail": "message 字段必须是字符串"},
    )


@app.get("/", include_in_schema=False)
@app.get("/index.html", include_in_schema=False)
def index():
    """返回单页应用入口；静态资源由 /static 挂载点提供。"""
    return FileResponse(os.path.join(WEB_DIR, "index.html"))


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    """浏览器默认会请求 favicon，直接返回 204 避免 404 噪音。"""
    return Response(status_code=204)


@app.get("/api/bootstrap")
def bootstrap():
    """页面初始化接口：应用信息、智能体卡片、历史消息、后端状态一次返回。"""
    return {
        "app": {
            "name": "SmartVoyage",
            "subtitle": "基于 A2A 的旅行智能助手",
            "version": "2.0",
        },
        "agents": agent_cards(),
        "messages": list(_engine.messages) if _engine is not None else [],
        "backend": backend_status(),
    }


@app.get("/api/agents")
def agents():
    """单独返回智能体卡片，便于前端刷新网络拓扑而不重建整个页面。"""
    return {"agents": agent_cards()}


@app.post("/api/chat")
def chat_api(payload: ChatRequest):
    """对话主接口：校验输入 → 调 main.py → 拆分选项/追问标记后返回。"""
    message = (payload.message or "").strip()
    if not message:
        return JSONResponse(status_code=400, content={"error": "请输入问题后再发送"})
    if len(message) > MAX_MESSAGE_LENGTH:
        return JSONResponse(
            status_code=400,
            content={"error": f"问题过长，最多 {MAX_MESSAGE_LENGTH} 个字符"},
        )

    # 规划类诉求先于 LLM 判断：向导只做规则解析，不依赖大模型，
    # 因此即使用户的 LLM 令牌不可用，也能一路问完并生成方案。
    if looks_like_trip_request(message):
        session = _create_trip_session()
        repo = get_planner().repo

        # 用户第一句可能已经说了城市/日期/人数/预算，先填进去，少问几轮
        prefill_from_message(session, message, repo=repo)

        slot = session.next_slot()
        if slot is None:
            # 极端情况：一句话把 9 项全说全了，直接出方案
            result = _finalize_trip(session)
            result.update(
                {
                    "options": [],
                    "ask": None,
                    "error": False,
                    "backend": backend_status(),
                }
            )
            return result

        remaining = TOTAL_STEPS - len(session.answers)
        if session.answers:
            reply = f"好，你提到的信息我先记下了，还剩 {remaining} 个问题就能出方案。"
        else:
            reply = "好，跟着 9 个小问题走一遍，就能拿到一份可下载的 Word / PDF 行程方案。"

        return {
            "reply": reply,
            "options": [],
            "ask": None,
            "error": False,
            "wizard": {
                "session_id": session.id,
                "question": build_question(slot, session, repo=repo),
            },
            "prefilled": list(session.answers.keys()),
            "backend": backend_status(),
        }

    configured, config_error = llm_config_status()
    if not configured:
        return JSONResponse(
            status_code=503,
            content={
                "error": "LLM 未配置",
                "detail": config_error,
                "hint": LLM_CONFIG_HINT,
            },
        )

    if get_engine() is None:
        return JSONResponse(
            status_code=503,
            content={
                "error": "对话后端未就绪",
                "detail": _engine_error,
                "hint": "请先安装依赖（uv sync），确认 LLM 配置后再重启 app.py",
            },
        )

    try:
        reply, options, ask = run_chat(message)
    except Exception as exc:
        return JSONResponse(
            status_code=500,
            content={"error": "处理失败", "detail": f"{type(exc).__name__}: {exc}"},
        )

    is_error = reply.startswith("处理失败") or reply.startswith("意图识别JSON解析失败")
    if is_error and ("401" in reply or "Incorrect API key" in reply):
        reply = (
            "LLM API Key 无效或已过期。请检查项目根目录 .env 中的 "
            "DASHSCOPE_API_KEY，保存后重启 app.py 再试。"
        )
    return {"reply": reply, "options": options, "ask": ask,
            "error": is_error, "backend": backend_status()}


@app.post("/api/reset")
def reset_api():
    """清空服务端会话历史；前端同时会清空本地消息列表。"""
    return {"ok": True, "cleared": reset_conversation()}


@app.post("/api/plan")
def plan_api(payload: PlanRequest):
    """结构化规划入口：输入约束，输出可渲染、可校验的行程 JSON。"""
    try:
        request = TripRequest(
            **payload.model_dump(
                exclude={"weather", "intercity_cost", "intercity_summary"}
            )
        )
        has_intercity = bool(payload.arrival_time or payload.departure_time)
        intercity = IntercityPlan(
            mode="train" if has_intercity else "none",
            summary=payload.intercity_summary,
            arrival_time=payload.arrival_time,
            departure_time=payload.departure_time,
            cost=payload.intercity_cost,
        )
        weather = [DayWeather(**item.model_dump()) for item in payload.weather]
        itinerary = get_planner().plan(request, weather=weather, intercity=intercity)
    except ValueError as exc:
        return JSONResponse(
            status_code=400,
            content={"error": "无法生成行程", "detail": str(exc)},
        )
    except Exception as exc:
        return JSONResponse(
            status_code=500,
            content={"error": "规划失败", "detail": f"{type(exc).__name__}: {exc}"},
        )
    return {"itinerary": itinerary.to_dict(), "text": itinerary_to_text(itinerary)}


@app.post("/api/plan/replan")
def replan_api(payload: ReplanRequest):
    """局部重规划：只重排目标景点所在的那一天，版本号 +1。"""
    try:
        itinerary = Itinerary.model_validate(payload.itinerary)
        updated = get_replanner().replace_poi(
            itinerary,
            old_poi_id=payload.old_poi_id,
            new_poi_id=payload.new_poi_id,
        )
    except ValueError as exc:
        return JSONResponse(
            status_code=400,
            content={"error": "无法重规划", "detail": str(exc)},
        )
    except Exception as exc:
        return JSONResponse(
            status_code=500,
            content={"error": "重规划失败", "detail": f"{type(exc).__name__}: {exc}"},
        )
    return {"itinerary": updated.to_dict(), "text": itinerary_to_text(updated)}


@app.post("/api/plan/alternatives")
def alternatives_api(payload: AlternativesRequest):
    """给某个景点列备选，供前端「换一个」使用。"""
    try:
        itinerary = Itinerary.model_validate(payload.itinerary)
        pois = get_replanner().alternatives(
            itinerary, poi_id=payload.poi_id, limit=payload.limit
        )
    except ValueError as exc:
        return JSONResponse(
            status_code=400,
            content={"error": "无法读取行程", "detail": str(exc)},
        )
    except Exception as exc:
        return JSONResponse(
            status_code=500,
            content={"error": "备选查询失败", "detail": f"{type(exc).__name__}: {exc}"},
        )
    return {"alternatives": [poi.model_dump(mode="json") for poi in pois]}


# ---------------------------------------------------------------- 多轮行程向导

@app.post("/api/trip/start")
def trip_start_api():
    """开始一次向导，返回第一张追问卡片。"""
    session = _create_trip_session()
    return {
        "session_id": session.id,
        "done": False,
        "step": 0,
        "total": TOTAL_STEPS,
        "question": build_question(
            session.next_slot(), session, repo=get_planner().repo
        ),
        "message": "",
        "error": False,
    }


@app.post("/api/trip/answer")
def trip_answer_api(payload: TripAnswerRequest):
    """提交一步回答：解析 → 填槽 → 返回下一问，填满后直接生成方案。"""
    with _trip_lock:
        session = _TRIP_SESSIONS.get(payload.session_id)
    if session is None:
        return JSONResponse(
            status_code=404, content={"error": "会话已过期，请重新开始规划"}
        )

    # 前端点卡片时会带 slot；自由输入则由后端按顺序取下一个缺口
    slot = payload.slot or session.next_slot()
    if slot is None or slot not in SLOT_ORDER:
        return JSONResponse(status_code=400, content={"error": f"未知步骤：{slot}"})

    repo = get_planner().repo
    city = session.answers.get("city")
    value, ok, message = parse_answer(
        slot,
        payload.message,
        cities=repo.cities,
        city_pois=repo.by_city(city) if city else (),
    )

    # 解析失败不前进，把同一个问题连同纠正提示一起返回
    if not ok:
        return {
            "session_id": session.id,
            "done": False,
            "step": session.step,
            "total": TOTAL_STEPS,
            "question": build_question(slot, session, repo=repo),
            "message": message,
            "error": True,
        }

    session.answers[slot] = value

    next_slot = session.next_slot()
    if next_slot is not None:
        return {
            "session_id": session.id,
            "done": False,
            "step": session.step,
            "total": TOTAL_STEPS,
            "question": build_question(next_slot, session, repo=repo),
            "message": "",
            "error": False,
        }

    try:
        return _finalize_trip(session)
    except ValueError as exc:
        return JSONResponse(
            status_code=400,
            content={"error": "无法生成行程", "detail": str(exc)},
        )
    except Exception as exc:
        return JSONResponse(
            status_code=500,
            content={"error": "规划失败", "detail": f"{type(exc).__name__}: {exc}"},
        )


@app.get("/api/trip/download/{itinerary_id}/{fmt}")
def trip_download_api(itinerary_id: str, fmt: str):
    """把已生成的行程导出成 Word 或 PDF 并返回文件流。"""
    fmt = (fmt or "").lower()
    if fmt not in ("docx", "pdf"):
        return JSONResponse(
            status_code=400, content={"error": "只支持 docx / pdf 两种格式"}
        )

    with _trip_lock:
        itinerary = _TRIP_ITINERARIES.get(itinerary_id)
    if itinerary is None:
        return JSONResponse(
            status_code=404, content={"error": "行程不存在或已过期，请重新生成"}
        )

    try:
        path = export_itinerary(itinerary, fmt)
    except Exception as exc:
        return JSONResponse(
            status_code=500,
            content={"error": "导出失败", "detail": f"{type(exc).__name__}: {exc}"},
        )

    # 不同格式给不同 MIME，浏览器才会识别成可下载文档而不是文本
    media_type = {
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "pdf": "application/pdf",
    }[fmt]
    return FileResponse(
        path, filename=safe_filename(itinerary, fmt), media_type=media_type
    )


def parse_args():
    """解析启动参数，默认监听 127.0.0.1:8501。"""
    parser = argparse.ArgumentParser(description="SmartVoyage Web 前端")
    parser.add_argument("--host", default=HOST, help=f"监听地址（默认 {HOST}）")
    parser.add_argument("--port", type=int, default=PORT, help=f"监听端口（默认 {PORT}）")
    return parser.parse_args()


def main_entry():
    """命令行启动入口：打印地址与配置状态，然后交给 uvicorn。"""
    args = parse_args()
    configured, config_error = llm_config_status()
    print("=" * 56)
    print(" SmartVoyage 旅行智能助手")
    print(f" 页面地址: http://{args.host}:{args.port}")
    print(f" 接口文档: http://{args.host}:{args.port}/api/docs")
    print(f" 静态目录: {os.path.realpath(STATIC_DIR)}")
    if configured:
        print(" LLM 配置: 已就绪")
    else:
        print(f" LLM 配置: 未就绪 - {config_error}")
    print(" 按 Ctrl+C 停止服务")
    print("=" * 56)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main_entry()
