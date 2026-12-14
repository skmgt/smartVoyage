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

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import uvicorn

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(BASE_DIR)
WEB_DIR = os.path.join(BASE_DIR, "web")
STATIC_DIR = os.path.join(WEB_DIR, "static")

# 保证 `import main` 与 `from SmartVoyage.config import Config` 都能正常工作
for _path in (PROJECT_DIR, BASE_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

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
        "description": "基于 LangChain 提供天气查询服务的助手",
        "url": "http://localhost:5005",
        "version": "1.0.0",
        "gate": 5005,
        "tone": "teal",
        "status": "online",
        "skills": [
            {
                "name": "execute weather query",
                "description": "执行天气查询，返回天气数据库结果，支持自然语言输入",
            }
        ],
        "examples": ["北京 2026-12-13 天气", "上海未来 5 天", "今天天气如何"],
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


class ChatRequest(BaseModel):
    message: str = ""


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
    return JSONResponse(
        status_code=400,
        content={"error": "请求参数不合法", "detail": "message 字段必须是字符串"},
    )


@app.get("/", include_in_schema=False)
@app.get("/index.html", include_in_schema=False)
def index():
    return FileResponse(os.path.join(WEB_DIR, "index.html"))


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return Response(status_code=204)


@app.get("/api/bootstrap")
def bootstrap():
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
    return {"agents": agent_cards()}


@app.post("/api/chat")
def chat_api(payload: ChatRequest):
    message = (payload.message or "").strip()
    if not message:
        return JSONResponse(status_code=400, content={"error": "请输入问题后再发送"})
    if len(message) > MAX_MESSAGE_LENGTH:
        return JSONResponse(
            status_code=400,
            content={"error": f"问题过长，最多 {MAX_MESSAGE_LENGTH} 个字符"},
        )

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
    return {"ok": True, "cleared": reset_conversation()}


def parse_args():
    parser = argparse.ArgumentParser(description="SmartVoyage Web 前端")
    parser.add_argument("--host", default=HOST, help=f"监听地址（默认 {HOST}）")
    parser.add_argument("--port", type=int, default=PORT, help=f"监听端口（默认 {PORT}）")
    return parser.parse_args()


def main_entry():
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
