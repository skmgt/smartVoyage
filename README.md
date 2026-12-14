# SmartVoyage 旅行智能助手

基于 A2A 协议与 MCP 工具的旅行助手，支持天气查询、火车票 / 机票查询与景点推荐。票务预订功能仍在开发中。

## 环境

- Python 3.14+
- MySQL 8（数据库 `travel_rag`）
- 阿里云百炼 / DashScope API Key

## 1. 配置 API Key

项目根目录已经准备好 `.env` 与 `.env.example`：

```ini
DASHSCOPE_API_KEY=sk-your-real-api-key
LLM_MODEL=qwen-plus
MYSQL_HOST=localhost
MYSQL_USER=root
MYSQL_PASSWORD=root
MYSQL_DATABASE=travel_rag
FLIGHT_API_KEY=your-variflight-api-key   # 飞常准，机票查询必填
```

把 `DASHSCOPE_API_KEY` 换成自己的 Key 即可。环境变量优先级高于 `.env`。

## 2. 初始化数据库

天气查询仍依赖 MySQL（`weather_data` 表），按需补齐即可：

```bash
.venv/Scripts/python.exe mcp_server/mcp_weather_server.py   # 启动时会自动建表
```

票务查询已改为直连第三方，**不再依赖本地票务表**：

- 火车票：12306 实时余票 + 票价，直达无票时自动查中转换乘
- 机票：飞常准 Aviation MCP，需要 `.env` 里配置 `FLIGHT_API_KEY`

>`sql/create_ticket_tables.sql` 是旧版本地票务表，现在仅作历史参考；`sql/create_table.sql` 会先 `DROP DATABASE`，只适合初始化全新的库。

## 3. 启动服务

按顺序在独立终端启动：

```bash
# 天气 MCP（8002）
.venv/Scripts/python.exe mcp_server/mcp_weather_server.py

# 票务 MCP（8001）
.venv/Scripts/python.exe mcp_server/mcp_ticket_server.py

# 天气 A2A（5005）
.venv/Scripts/python.exe a2a_server/weather_server.py

# 票务查询 A2A（5006）
.venv/Scripts/python.exe a2a_server/ticket_server.py

# Web 页面（8501）
.venv/Scripts/python.exe app.py
```

浏览器访问 <http://127.0.0.1:8501>，接口文档在 <http://127.0.0.1:8501/api/docs>。

修改 `.env` 后需要重启 A2A 服务与 `app.py`，因为配置只在进程启动时读取。

## 端口

| 服务 | 端口 |
|---|---|
| 票务 MCP | 8001 |
| 天气 MCP | 8002 |
| 票务预订 MCP | 8003（预留） |
| 天气 A2A | 5005 |
| 票务查询 A2A | 5006 |
| 票务预订 A2A | 5007（开发中） |
| Web | 8501 |

## 依赖说明

当前依赖按最新版本解析，重点适配了 mcp 2.x：

- `streamablehttp_client` → `streamable_http_client`
- `FastMCP` → `MCPServer`
- MCP 传输参数改由 `MCPServer.run(transport="streamable-http", host=..., port=...)` 传入

安装 / 升级：

```bash
uv sync
uv lock --upgrade
```

## 安全

- `.env` 已加入 `.gitignore`，不要提交真实 Key。
- 天气 / 票务 MCP 只允许 `SELECT` / `WITH` 查询，拒绝写操作和多语句。
