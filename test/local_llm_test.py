# -*- Coding:UTF-8 -*- #
"""
@filename:local_llm_test.py
@author:skmgt
@time:2026-12-12
"""
import requests, json

r = requests.post(
    "http://localhost:8080/v1/chat/completions",
    json={
        "model": "local-model",
        "messages": [{"role": "user", "content": "你好,你是谁"}],
        "stream": True,
    },
    stream=True,
)
for line in r.iter_lines():
    if line.startswith(b"data: ") and line != b"data: [DONE]":
        delta = json.loads(line[6:])["choices"][0]["delta"]
        print(delta.get("content", ""), end="", flush=True)
