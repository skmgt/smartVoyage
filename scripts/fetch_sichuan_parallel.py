"""把 PBF 剩余区间切成多段并发下载，再拼接回主文件。

背景：download.openstreetmap.fr 对单连接限速到 10~15 KB/s，119MB 的四川
切片要下近一小时；但同一 IP 开多条连接能各自跑满，所以分片后总吞吐显著提升。
关键是每段写独立临时文件——之前多个 curl 同时用 -C - 写同一个文件，
互相截断，才反复出现 PBF error: unexpected EOF。

运行方式：
    .venv/Scripts/python.exe scripts/fetch_sichuan_parallel.py
    无参数；默认 8 个分片（CHUNKS），路径与总量均为脚本内常量。

依赖：
    - 仅标准库：urllib.request / threading / pathlib / time / sys；
    - 可访问 download.openstreetmap.fr（HTTP Range 请求必须被支持）；
    - 目标目录 data/raw/osm/ 需可写；主文件可已存在（支持从已有字节处继续）。

工作流程：
    1) 读主文件已有大小 base，若已完整则直接返回 0；
    2) 把 [base, TOTAL) 等分成 CHUNKS 段，每段对应一个 .sichuan.partN 临时文件；
    3) 每段一个线程，通过 Range 请求并发下载，段内失败自动重试并支持段内续传；
    4) 主线程轮询进度并打印速度/剩余时间；
    5) 校验每段大小无误后，按顺序追加到主文件并删除临时段文件。
"""
from __future__ import annotations

import sys
import threading
import time
import urllib.request
from pathlib import Path

URL = "https://download.openstreetmap.fr/extracts/asia/china/sichuan-latest.osm.pbf"
# 仓库根目录：脚本位于 scripts/ 下，parent.parent 即项目根
ROOT = Path(__file__).resolve().parent.parent
# 最终要产出的主文件路径（planner / poi pipeline 读取的同一路径）
TARGET = ROOT / "data" / "raw" / "osm" / "sichuan-latest.osm.pbf"
# 远端对象的精确字节数，用于判断是否下完、以及切片区间的上界
TOTAL = 119388289
CHUNKS = 8  # 并发分片数；加大可提升吞吐，但也更容易被服务端限流
# openstreetmap.fr 会拒绝没有 UA 的请求，这里给一个可识别的标识
UA = {"User-Agent": "SmartVoyage/1.0 (poi-pipeline)"}

# 以下三个全局变量由多个下载线程共享，必须配锁访问：
_lock = threading.Lock()  # 保护 _done / _errors 的互斥锁
_done = [0]  # 已下载字节数；用单元素列表实现闭包内可变计数器
_errors: list[str] = []  # 失败重试记录，最后统一打印（不中断整体下载）


def _download(url: str, path: Path, start: int, end: int, tries: int = 6) -> None:
    """下载闭区间 [start, end] 到 path，支持段内续传，失败最多重试 tries 次。

    参数：
        url   : 远端地址，按 Range 请求取片段；
        path  : 该段专属的临时文件（绝不能与其他段共用，否则会互相截断）；
        start : 该段在远端文件中的起始字节（含）；
        end   : 该段在远端文件中的结束字节（含）；
        tries : 最大尝试次数，用尽后抛 RuntimeError。

    异常：
        RuntimeError：多次重试后该段仍不完整。
    """
    expect = end - start + 1  # 本段应有的总字节数（闭区间长度）
    for attempt in range(1, tries + 1):
        # 段内续传：临时文件已有多少字节，就从 start+have 继续请求
        have = path.stat().st_size if path.exists() else 0
        if have >= expect:
            # 已经完整（have 只可能等于 expect，多出来的情况理论上不会发生）
            _bump(expect - have) if have > expect else None
            return
        # 段内也支持续传：已经有的字节不再重下
        s = start + have
        # Range 头指定闭区间；服务端应返回 206 Partial Content
        req = urllib.request.Request(url, headers={**UA, "Range": f"bytes={s}-{end}"})
        try:
            # "ab" 追加写：与 Range 起点配合，保证文件内容与远端字节顺序一致
            with urllib.request.urlopen(req, timeout=120) as resp, path.open("ab") as fh:
                while True:
                    buf = resp.read(65536)  # 64KB 一块，兼顾吞吐与进度更新频率
                    if not buf:
                        break  # 读到本段末尾
                    fh.write(buf)
                    _bump(len(buf))  # 累加全局进度计数
        except Exception as exc:  # 网络抖动就重试这一段
            # 记录失败原因（只留类型名，避免日志过长），等待后重试
            _errors.append(f"段 {start}-{end} 第 {attempt} 次失败: {type(exc).__name__}")
            time.sleep(3)
            continue
        # 正常读完但服务端可能提前断流，需再次比对文件大小
        if path.stat().st_size >= expect:
            return
    raise RuntimeError(f"段 {start}-{end} 多次重试仍未完成")


def _bump(n: int) -> None:
    """线程安全地累加已下载字节数（n 可为正；进度用途，不影响文件内容）。"""
    with _lock:
        _done[0] += n


def main() -> int:
    """切分剩余区间、并发下载、校验并拼接；返回进程退出码（0 成功）。"""
    base = TARGET.stat().st_size  # 主文件已有字节数（不存在时由调用方保证目录存在）
    print(f"已有 {base} / {TOTAL} 字节（{base * 100 / TOTAL:.1f}%）", flush=True)
    if base >= TOTAL:
        print("已完整，无需下载", flush=True)
        return 0

    rest = TOTAL - base  # 剩余待下载字节数
    step = -(-rest // CHUNKS)  # 向上取整，保证最后一段能覆盖到末尾
    parts: list[tuple[Path, int, int]] = []
    for i in range(CHUNKS):
        # 第 i 段的起止字节（闭区间），末段用 min 夹到 TOTAL-1
        s = base + i * step
        e = min(base + (i + 1) * step - 1, TOTAL - 1)
        if s > TOTAL - 1:
            break  # 剩余量小于分片数时，后续段为空，直接跳过
        # 每段一个独立临时文件，避免并发写同一文件互相截断
        parts.append((TARGET.parent / f".sichuan.part{i}", s, e))

    for p, _, _ in parts:
        # 清理上次异常退出遗留的段文件，避免 size 已达标却内容错位
        p.unlink(missing_ok=True)

    def worker(p: Path, s: int, e: int) -> None:
        """线程入口：下载单段，异常只记录不抛出，避免线程静默崩溃。"""
        try:
            _download(URL, p, s, e)
        except Exception as exc:
            _errors.append(str(exc))

    threads = [threading.Thread(target=worker, args=pt) for pt in parts]
    t0 = time.time()  # 计时起点，用于计算平均速度与 ETA
    for t in threads:
        t.start()  # 所有分片同时开跑，靠多连接突破单连接限速

    last = -1
    # 主线程轮询进度：等所有工作线程结束；active_count()>1 兜底等待未 join 的线程
    while any(t.is_alive() for t in threads) or threading.active_count() > 1:
        time.sleep(5)  # 每 5 秒刷新一次，避免刷屏
        got = _done[0]
        if got != last:  # 仅在有新进展时打印
            # 平均速度（KB/s）、总进度百分比、按当前速度估算的剩余分钟数
            speed = got / max(time.time() - t0, 1) / 1024
            pct = (base + got) * 100 / TOTAL
            eta = (TOTAL - base - got) / max(got / max(time.time() - t0, 1), 1) / 60
            print(f"  {pct:5.1f}%  +{got // 1024:5d}KB  {speed:6.1f}KB/s  剩余约 {eta:4.1f} 分钟",
                  flush=True)
            last = got
        if not any(t.is_alive() for t in threads):
            break  # 所有段都结束了，提前跳出

    for t in threads:
        t.join()  # 确保线程完全退出，再检查结果与拼文件

    if _errors:
        # 只打印最近 5 条，完整历史意义不大且容易淹没关键信息
        print("部分段有重试记录:", flush=True)
        for e in _errors[-5:]:
            print("   ", e, flush=True)

    missing = [str(p) for p, _, _ in parts if not p.exists()]
    if missing:
        print("段文件缺失:", missing, flush=True)
        return 1

    # 拼接前先校验每段大小：大小不符说明内容不完整或错位，直接失败
    sizes = [(p, e - s + 1) for p, s, e in parts]
    for p, want in sizes:
        if p.stat().st_size != want:
            print(f"段 {p.name} 大小不符：{p.stat().st_size} != {want}", flush=True)
            return 1

    # 按分片顺序追加到主文件；加锁保证与其他潜在写入者互斥
    with TARGET.open("ab") as out, _lock:
        for p, _ in sizes:
            out.write(p.read_bytes())  # 段文件体积不大，可直接读入内存后写入
            p.unlink()  # 写入成功即删除临时段，便于中断后重跑
    final = TARGET.stat().st_size
    print(f"拼接完成：{final} / {TOTAL} 字节", flush=True)
    return 0 if final == TOTAL else 1  # 最终大小必须精确等于远端总量


if __name__ == "__main__":
    # Windows 控制台默认 GBK，打印中文/进度符号前先切到 UTF-8
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
