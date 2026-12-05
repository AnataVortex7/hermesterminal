#!/bin/bash
# Always-on box. Reachable (a) over the PUBLIC URL with SSH_TOKEN: /ssh tunnel + /exec, and (b) optionally over Tailscale.
# Tailscale is OPTIONAL: without TAILSCALE_AUTHKEY (or if it fails) everything else still starts.
export TZ="${TZ:-Asia/Kolkata}"
export HOME=/root
HOST="${TAILSCALE_HOSTNAME:-hermes-cloud}"
STATE_DIR="${TS_STATE_DIR:-/var/lib/tailscale}"
mkdir -p /var/run/tailscale /var/run/sshd "$STATE_DIR" /var/lib/hermes

# --- sshd: bound to localhost only; the public /ssh tunnel (token) and the tailnet are the only ways in ---
passwd -d root >/dev/null 2>&1
cat > /etc/ssh/sshd_config.hermes <<CFG
Port 2222
ListenAddress 127.0.0.1
HostKey /etc/ssh/ssh_host_ed25519_key
PermitRootLogin yes
PasswordAuthentication yes
PermitEmptyPasswords yes
UsePAM no
PrintMotd no
ClientAliveInterval 30
ClientAliveCountMax 6
CFG
[ -f /etc/ssh/ssh_host_ed25519_key ] || ssh-keygen -q -t ed25519 -N "" -f /etc/ssh/ssh_host_ed25519_key
start_sshd() { pgrep -f "sshd -f /etc/ssh/sshd_config.hermes" >/dev/null || /usr/sbin/sshd -f /etc/ssh/sshd_config.hermes; }

start_ts() {
  pkill tailscaled 2>/dev/null; sleep 1
  tailscaled --state="$STATE_DIR/tailscaled.state" \
             --tun=userspace-networking \
             --socks5-server=localhost:1055 >/var/log/tailscaled.log 2>&1 &
  sleep 3
  timeout 90 tailscale up --authkey="$TAILSCALE_AUTHKEY" --hostname="$HOST" \
               --accept-dns=false --accept-routes=false \
    || echo "!! tailscale up failed, will retry"
  # expose local sshd as port 22 on the tailnet only
  timeout 30 tailscale serve --bg --tcp=22 tcp://localhost:2222 || echo "!! tailscale serve failed"
  # file-manager API (fsd.py, started by health.py) on the tailnet only
  [ "${FS_ENABLED:-1}" = "0" ] || timeout 30 tailscale serve --bg --tcp="${FS_PORT:-8765}" "tcp://localhost:${FS_PORT:-8765}" || echo "!! tailscale serve (fs) failed"
  echo ">> Tailscale IP: $(tailscale ip -4 2>/dev/null)"
}

start_backup() { python3 /app/backup.py >>/var/log/hermes-backup.out 2>&1 & }
backup_on() { case "${BACKUP_ENABLED:-1}" in 0|false|no|off) return 1;; *) return 0;; esac; }

# the order matters: oomguard first (it protects everything after it), then the public server, then sshd
python3 /app/oomguard.py >>/var/log/oomguard.out 2>&1 &
python3 /app/health.py &
start_sshd
# backup/restore through the Telegram backup server (built-in fallback token; see backup.py). Any failure is logged and skipped.
backup_on && start_backup

if [ -n "$TAILSCALE_AUTHKEY" ]; then
  start_ts &
else
  echo ">> TAILSCALE_AUTHKEY not set: Tailscale is off. Use the public URL: /ssh-client (ssh) or POST /exec (assistant)."
fi

fails=0
while true; do   # watchdog
  if [ -n "$TAILSCALE_AUTHKEY" ]; then
    if tailscale status >/dev/null 2>&1 && pgrep -x tailscaled >/dev/null; then fails=0
    else fails=$((fails+1)); [ "$fails" -ge 3 ] && { echo "!! restarting tailscaled"; start_ts & fails=0; }; fi
  fi
  start_sshd
  pgrep -f /app/oomguard.py >/dev/null || { python3 /app/oomguard.py >>/var/log/oomguard.out 2>&1 & }
  pgrep -f /app/health.py >/dev/null || { python3 /app/health.py & }
  backup_on && { pgrep -f /app/backup.py >/dev/null || start_backup; }
  sleep 20
done
