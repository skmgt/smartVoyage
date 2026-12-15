#!/usr/bin/env bash
# 四川 pbf 断点续传：openstreetmap.fr 的连接经常在 10~20MB 处被掐断，
# 单次 curl 的 --retry 不足以覆盖，用外层循环反复续传直到字节数达标。
#
# 用法：
#   bash scripts/fetch_sichuan.sh
#   无参数、无环境变量；路径均相对于仓库根目录。
#
# 依赖：
#   - bash（需支持 $(...) 与 [ -ge ] 整数比较）
#   - curl（需支持 -C - 断点续传与 --max-time）
#   - stat（GNU coreutils 版，使用 -c %s 取文件字节数；Git Bash/WSL 自带）
#
# 退出码：
#   0 = 文件已达到 TARGET 字节数；1 = 重试次数用尽仍不完整。
#
# 原理：
#   每轮先读本地文件当前大小，未达标则用 curl -C - 从断点继续写同一个文件，
#   循环上限 200 轮；TARGET 为远端对象的总字节数，用于判定「下完了」。
set -u
# 切到仓库根目录（脚本位于 scripts/ 下），保证下面的相对路径可用
cd "$(dirname "$0")/.." || exit 1

# 远端四川切片地址（openstreetmap.fr 的每日更新 latest 文件）
URL="https://download.openstreetmap.fr/extracts/asia/china/sichuan-latest.osm.pbf"
# 本地落盘路径，与 poi pipeline 读取的路径保持一致
OUT="data/raw/osm/sichuan-latest.osm.pbf"
# 期望的总字节数；等于即认为下载完整
TARGET=119388289
# 确保输出目录存在（首次运行时 data/raw/osm 可能还不存在）
mkdir -p data/raw/osm

# 最多重试 200 轮，每轮做一次断点续传
for i in $(seq 1 200); do
  # 读取当前已下载字节数；文件不存在时 stat 会失败，用 echo 0 兜底
  size=$(stat -c %s "$OUT" 2>/dev/null || echo 0)
  # 已达目标大小则直接成功退出，不再发起请求
  if [ "$size" -ge "$TARGET" ]; then
    echo "完成：$size / $TARGET 字节"
    exit 0
  fi
  echo "[$i] 当前 $size 字节，续传中……"
  # -s 静默进度条；-L 跟随重定向；--max-time 600 单次最多 10 分钟；
  # --connect-timeout 30 建连超时 30 秒；-C - 从本地文件末尾继续下载；
  # -o 指定输出文件（与 -C - 配合即原地追加）
  curl -sL --max-time 600 --connect-timeout 30 -C - -o "$OUT" "$URL"
  # $? 需要在 curl 之后立刻读取，所以这里单独打印，便于判断是被掐断还是正常结束
  echo "  curl exit=$? 现在 $(stat -c %s "$OUT" 2>/dev/null || echo 0) 字节"
  # 稍等 2 秒，避免服务端限流/连接尚未释放就立刻重连
  sleep 2
done

# 循环耗尽仍未达标，返回失败让调用方（人工或上层脚本）感知
echo "重试次数用尽，文件仍不完整"
exit 1
