# -*- Coding:UTF-8 -*- #
"""
@filename:local_llm_test.py
@author:skmgt
@time:2026-12-12

本地大模型（OpenAI 兼容接口）流式连通性手工验证脚本。

用途：
    在真实发起 Agent 请求之前，先确认本地推理服务（如 LM Studio / llama.cpp
    server / Ollama 的 OpenAI 兼容端点）已经启动、模型名可用，并且 SSE
    流式返回格式符合预期，避免把「服务没起来」误判成「业务代码有 bug」。

运行方式：
    .venv/Scripts/python.exe test/local_llm_test.py

依赖：
    - requests：发送 POST 请求并逐行读取流式响应；
    - 本地已启动的推理服务，默认监听 http://localhost:8080（LM Studio 默认端口）。
      若使用其他端口/地址，改下面的 URL 即可。

说明：
    这是脚本而非 unittest 用例，运行时不会联网断言，只把模型输出直接打到终端。
"""
import requests, json

# 调用 OpenAI 兼容的 /v1/chat/completions 接口
# stream=True（请求参数）要求服务端以 SSE 增量返回；stream=True（requests 参数）
# 让客户端不要一次性读完全部响应体，可以边到边处理。
r = requests.post(
    "http://localhost:8080/v1/chat/completions",
    json={
        "model": "local-model",  # 服务端加载的模型标识，需与本机实际模型名一致
        "messages": [{"role": "user", "content": "你好,你是谁"}],
        "stream": True,
    },
    stream=True,
)
# 逐行读取 SSE：每行形如 "data: {...}"，流结束时服务端下发 "data: [DONE]"
for line in r.iter_lines():
    # 跳过空行/心跳行，以及结束标记，只处理真正的 JSON 增量
    if line.startswith(b"data: ") and line != b"data: [DONE]":
        # line[6:] 去掉 "data: " 前缀后再解析；delta 是本次增量片段
        delta = json.loads(line[6:])["choices"][0]["delta"]
        # 首帧可能只有 role 没有 content，用 get 兜底并立即 flush 以保证逐字显示
        print(delta.get("content", ""), end="", flush=True)
