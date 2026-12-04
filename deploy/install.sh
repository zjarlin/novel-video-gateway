#!/usr/bin/env bash
# 在目标主机上安装/更新小说视频网关。必须以 root 运行，且 /etc/novel-video.env 已存在。
set -euo pipefail
SRC="${1:-/opt/novel-video-gateway}"
ENVF=/etc/novel-video.env
[ "$(id -u)" -eq 0 ] || { echo "需要 root" >&2; exit 1; }
[ -f "$SRC/gateway.py" ] || { echo "缺少 $SRC/gateway.py" >&2; exit 1; }
[ -f "$ENVF" ] || { echo "缺少 $ENVF（参考 README 的变量清单）" >&2; exit 1; }
for key in NOVEL_PORT NOVEL_DATA TTS_BASE; do
  grep -q "^$key=" "$ENVF" || { echo "$ENVF 缺少 $key" >&2; exit 1; }
done
install -m 0644 "$SRC/deploy/novel-video.service" /etc/systemd/system/novel-video.service
systemctl daemon-reload
systemctl enable --now novel-video
systemctl restart novel-video
sleep 2
systemctl is-active --quiet novel-video || { journalctl -u novel-video -n 40 --no-pager; exit 1; }
port=$(grep '^NOVEL_PORT=' "$ENVF" | cut -d= -f2)
curl -fsS -o /dev/null "http://127.0.0.1:$port/" && echo "novel-video 已就绪：127.0.0.1:$port"
