#!/usr/bin/env bash
# نفق عام إلى منفذ محلي. الاعتماد على مزوّد واحد هشّ — جرّبنا ذلك
# فارتطمنا بـ429 من كلاودفلير — فنجرّب خمسة بالتتابع حتى ينجح أحدها.
# الاستعمال: tunnel.sh <port> <outfile>
set -u
PORT="${1:-8099}"
OUT="${2:-/tmp/tunnel_url}"
LOG=/tmp/tunnel.log
: > "$LOG"
rm -f "$OUT"

have() { command -v "$1" >/dev/null 2>&1; }

wait_url() {
  # ينتظر ظهور رابط https في السجلّ المعطى
  local f="$1" secs="$2" pat="$3" i u
  for i in $(seq 1 "$secs"); do
    # تُستبعد صفحات لوحات المزوّدين: ليست أنفاقاً
    u=$(grep -ohE "$pat" "$f" 2>/dev/null \
        | grep -v -E 'console\.|dashboard\.|docs\.' | head -1)
    if [ -n "$u" ]; then printf '%s' "$u"; return 0; fi
    sleep 1
  done
  return 1
}

check() {
  # لا نثق برابط قبل أن يردّ بآلتنا نحن. مجرّد رمز 200 لا يكفي: صفحة
  # لوحة المزوّد تردّ 200 أيضاً، وقد أخذناها مرّة على أنها النفق.
  local u="$1" i
  for i in $(seq 1 12); do
    if curl -sf -m 6 "$u/ping" 2>/dev/null | grep -q '"ok"'; then
      return 0
    fi
    sleep 2
  done
  return 1
}

try_cloudflared() {
  have cfd || return 1
  echo "— كلاودفلير" >> "$LOG"
  : > /tmp/cf.log
  nohup cfd tunnel --url "http://127.0.0.1:$PORT" --no-autoupdate \
    --protocol http2 >> /tmp/cf.log 2>&1 &
  echo $! > /tmp/cf.pid
  local u
  u=$(wait_url /tmp/cf.log 45 'https://[a-z0-9-]+\.trycloudflare\.com') || {
    kill "$(cat /tmp/cf.pid)" 2>/dev/null; return 1; }
  check "$u" || { kill "$(cat /tmp/cf.pid)" 2>/dev/null; return 1; }
  printf '%s' "$u" > "$OUT"; return 0
}

try_ssh() {
  # localhost.run و serveo و pinggy: كلها أنفاق عبر SSH بلا حساب
  local host="$1" user="$2" pat="$3" extra="${4:-}"
  echo "— $host" >> "$LOG"
  local lg="/tmp/ssh_${host//[.:]/_}.log"
  : > "$lg"
  nohup ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
    -o ServerAliveInterval=30 -o ExitOnForwardFailure=yes $extra \
    -R "80:127.0.0.1:$PORT" "$user@$host" >> "$lg" 2>&1 &
  local pid=$!
  echo $pid > "/tmp/ssh_${host//[.:]/_}.pid"
  local u
  u=$(wait_url "$lg" 35 "$pat") || { kill $pid 2>/dev/null; return 1; }
  check "$u" || { kill $pid 2>/dev/null; return 1; }
  printf '%s' "$u" > "$OUT"; return 0
}

try_bore() {
  have bore || return 1
  echo "— bore" >> "$LOG"
  : > /tmp/bore.log
  nohup bore local "$PORT" --to bore.pub >> /tmp/bore.log 2>&1 &
  echo $! > /tmp/bore.pid
  local p
  p=$(wait_url /tmp/bore.log 30 'remote_port=[0-9]+') || {
    kill "$(cat /tmp/bore.pid)" 2>/dev/null; return 1; }
  local u="http://bore.pub:${p#remote_port=}"
  check "$u" || { kill "$(cat /tmp/bore.pid)" 2>/dev/null; return 1; }
  printf '%s' "$u" > "$OUT"; return 0
}

for attempt in 1 2; do
  try_cloudflared && { echo "كلاودفلير نجح" >> "$LOG"; exit 0; }
  try_ssh localhost.run nokey 'https://[a-z0-9]+\.lhr\.life' \
    && { echo "localhost.run نجح" >> "$LOG"; exit 0; }
  try_ssh serveo.net serveo 'https://[a-z0-9]+\.serveo\.net' \
    && { echo "serveo نجح" >> "$LOG"; exit 0; }
  try_ssh a.pinggy.io tcp 'https://[a-z0-9-]+\.a\.free\.pinggy\.link' '-p 443' \
    && { echo "pinggy نجح" >> "$LOG"; exit 0; }
  try_bore && { echo "bore نجح" >> "$LOG"; exit 0; }
  echo "الجولة $attempt فشلت، انتظار قبل الإعادة" >> "$LOG"
  sleep 20
done
echo "كل المزوّدين فشلوا" >> "$LOG"
exit 1
