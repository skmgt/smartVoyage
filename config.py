# -*- Coding:UTF-8 -*- #
"""
@filename:config.py
@author:skmgt
@time:2026-12-12

配置优先级：环境变量 > 项目根目录 .env > 代码内默认值。
请勿把真实 API Key 提交到代码仓库。
"""
import os
from pathlib import Path

# 自动读取项目根目录的 .env（python-dotenv 为可选依赖，缺失时静默跳过）
try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().with_name(".env"))
except Exception:
    pass

# 原项目里的占位 Key，仅用于兼容旧代码；检测到它时不会真正发起请求
PLACEHOLDER_API_KEY = "sk-67320312aa3e4fsdfsss3411aa0d7"

# 项目根目录（E:\Projects），保持原日志路径逻辑
project_root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


def _env(*names, default=""):
    """按顺序读取第一个非空环境变量。"""
    for name in names:
        value = os.getenv(name, "").strip()
        if value:
            return value
    return default


# 定义配置文件
class Config:
    """集中读取运行期配置。

    所有字段都在实例化时一次性读入，修改 `.env` 后必须重启进程才会生效。
    这样做的原因是 A2A / MCP 服务都是长驻进程，避免运行中配置漂移。
    """

    def __init__(self):
        """按“环境变量 > .env > 默认值”的优先级加载全部配置。"""
        # 大模型配置：兼容 DashScope、OpenAI 以及 Ollama 等 OpenAI 兼容端点
        self.base_url = _env(
            "LLM_BASE_URL",
            "DASHSCOPE_BASE_URL",
            default="https://dashscope.aliyuncs.com/compatible-mode/v1",
        )
        self.api_key = _env(
            "DASHSCOPE_API_KEY",
            "LLM_API_KEY",
            "OPENAI_API_KEY",
            default=PLACEHOLDER_API_KEY,
        )
        self.model_name = _env("LLM_MODEL", "DASHSCOPE_MODEL", default="qwen-plus")

        # 数据库配置：新版天气/票务链路已改为实时接口，这里仅保留给旧脚本和兼容代码使用
        self.host = _env("MYSQL_HOST", default="localhost")
        self.user = _env("MYSQL_USER", default="root")
        self.password = _env("MYSQL_PASSWORD", default="root")
        self.database = _env("MYSQL_DATABASE", default="travel_rag")

        # 飞常准（VariFlight）Aviation MCP：航班动态 / 机票价格 / 机场天气
        # Key 在 https://ai.variflight.com/keys 创建，写入 .env 的 VARIFLIGHT_API_KEY
        self.flight_api_key = _env("FLIGHT_API_KEY", "FLIGHT_KEY")
        self.flight_mcp_url = _env(
            "FLIGHT_MCP_URL",
            default="https://ai.variflight.com/servers/aviation/mcp",
        )

        # 日志配置：project_root 指向项目上一级，再拼回 SmartVoyage/logs，保持旧目录结构
        self.log_file = os.path.join(project_root, "SmartVoyage", "logs/app.log")

    @property
    def api_key_configured(self) -> bool:
        """判断是否配置了看起来可用的 Key，避免拿着占位值去请求接口。

        不强制长度，兼容 Ollama 等本地 OpenAI 兼容服务使用的任意 Key。
        """
        key = (self.api_key or "").strip()
        if not key or key == PLACEHOLDER_API_KEY:
            return False
        lowered = key.lower()
        if lowered.startswith(("your", "sk-xxx", "sk-your", "replace")):
            return False
        return True


if __name__ == "__main__":
    conf = Config()
    print("log_file:", conf.log_file)
    print("model:", conf.model_name)
    print("api_key_configured:", conf.api_key_configured)
