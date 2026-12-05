# hermes-ts

All env vars are optional now (see the list). The same image can be deployed on two or more hosts at once.

## Env vars
- SSH_TOKEN          secret for the public SSH tunnel (/ssh) and /exec. Set it! If unset, PROXY_PASSWORD is used, else a random token is
                     generated once and printed in the deploy log ("SSH_TOKEN was not set -> generated one: ...").
- TAILSCALE_AUTHKEY  OPTIONAL. Without it Tailscale is simply off (nothing else is affected). Reusable + Ephemeral key if you use it.
- TAILSCALE_HOSTNAME OPTIONAL, default hermes-cloud. Give every deployment its own name if both use Tailscale.
- PUBLIC_URL         optional self-ping target (Render RENDER_EXTERNAL_URL and Koyeb KOYEB_PUBLIC_DOMAIN are detected automatically)
- BACKUP_NAME        name of this box in the Telegram backup (see Backup). Must differ per deployment; auto-derived when not set.
- TGBAK_TOKEN        backup token (bk_tok_...). No token is stored in the code: backup/restore stays OFF until you set it. TGBAK_URL optional.

## Connect over the public URL (no Tailscale needed)
Real ssh (scp / rsync / port-forward work too), tunnelled through a WebSocket on the same public URL:
    curl -fsSL https://YOUR-URL/ssh-client -o ~/hermes-ssh.py
    export HERMES_TOKEN=<SSH_TOKEN>
    ssh -o ProxyCommand="python3 ~/hermes-ssh.py https://YOUR-URL" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null root@hermes
    ssh <same options> root@hermes 'any command'          # for an assistant
  or put this in ~/.ssh/config and just run `ssh hermes`:
    Host hermes
      User root
      ProxyCommand python3 ~/hermes-ssh.py https://YOUR-URL
      StrictHostKeyChecking no
      UserKnownHostsFile /dev/null
For an AI agent that cannot open a WebSocket / ssh (most sandboxes only allow plain HTTPS), use the HTTP runner:
    curl -s -X POST https://YOUR-URL/exec -H "X-Ssh-Token: $SSH_TOKEN" \
         -d '{"cmd":"ls -la /root && free -m","timeout":60,"cwd":"/root"}'
    -> {"rc":0,"output":"...","timed_out":false,"truncated":false,"seconds":0.1}    (stdout+stderr merged, output capped at 1 MB)
  Platform proxies cut HTTP requests after ~60-100 s: for long jobs run `nohup cmd >/root/job.log 2>&1 &` and poll the log.
  If the OOM guard kills your command, its message ("[OOMGUARD] ... Killed PID ...", rc 137) is part of the output, so the agent sees why.
Security: sshd listens on 127.0.0.1 only. /ssh and /exec are refused without the token (failed attempts are slowed down, token compared in
constant time). The dashboard "/" and /health stay open and read-only. SSH_PUBLIC=0 turns /ssh and /exec off. Anyone with the token is root.

## Tailscale (optional, as before)
    ssh root@hermes-cloud
    ssh -t root@hermes-cloud tmux new -A -s hermes
sshd is also published by `tailscale serve` inside your tailnet (no password there). If Tailscale is down or not configured, the public
URL above keeps working.

Self-ping (health.py): GET <public url>/health with 3s timeout, then sleep 5s, forever.

Dashboard: open your public URL "/" (read-only: CPU/RAM of container + shared host, disk, load, Tailscale/sshd status,
top processes, red alerts). Auto-refreshes every 2s while the tab is visible; the server samples /proc only while
someone is viewing "/" or "/api" (self-ping uses /health and never triggers sampling), so idle cost is ~0.
Command lines are shown with passwords/keys/tokens redacted.

OOM guard (oomguard.py v3): polls memory every few ms (page cache excluded). If free RAM < OOM_FREE_PCT (default 10%) it SIGKILLs the biggest
process (never tailscaled/sshd/health.py/oomguard.py/start.sh) after writing a message to that process's stderr/stdout, so the SSH caller or the
/exec caller sees "[OOMGUARD] ... Killed PID ..." and exit code 137. Kills are logged in /var/log/oomguard.log and shown on the dashboard.
What was fixed in v3 (why the box still crashed sometimes):
  * The limit is now the SMALLEST of OOM_LIMIT_BYTES / RAM_LIMIT_MB, the cgroup limit and the real RAM the kernel sees (MemTotal). On a microVM host
    (Koyeb, Fly...) the cgroup says "max" and the old code assumed 512 MB although the VM only has ~440 MB, so the machine hit its real wall before the
    guard's trigger. In that case it now measures MemTotal-MemAvailable of the whole machine.
  * Only the EXACT scripts /app/start.sh, /app/health.py, /app/oomguard.py are protected. Before, any command line merely CONTAINING "start.sh" or
    "health.py" (e.g. your own `bash start.sh`) was treated as protected and skipped while it ate the RAM.
  * Default trigger is 10% free (as documented; the code had 5%).
Env: OOM_FREE_PCT, OOM_POLL_MS, OOM_LIMIT_BYTES (override limit). Note: RAM held in tmpfs (/dev/shm, tmpfs /tmp) belongs to no process, killing cannot free it.

Dashboard shows ONLY this container's plan allotment (no host CPU/RAM/load/uptime): CPU vs vCPU quota, RAM working set vs cgroup limit,
disk via `du` of /root,/app,/tmp, uptime since PID 1 started. If the platform hides the limits set CPU_LIMIT (vCPU), RAM_LIMIT_MB, DISK_LIMIT_MB
(defaults 0.1 vCPU / 512 MB / 15 GB). oomguard uses the same RAM limit.

Container-aware commands (cgshim.py): `free`, `nproc`, `uptime`, `top`, `df`, `lscpu` are symlinked in /usr/local/bin and show ONLY this
container's plan (cgroup limit / RAM_LIMIT_MB, CPU_LIMIT, DISK_LIMIT_MB), so an SSH user or assistant never sees the host's totals and does not
need to be told the box is shared. Use /usr/bin/free etc. to see the raw host view. Raw `cat /proc/meminfo` / `/proc/cpuinfo` still show the host
(only lxcfs could change that; it needs FUSE/privileges that most PaaS hosts don't give).

File manager API (fsd.py): runs inside health.py as one idle thread (no extra process), listens on 127.0.0.1:FS_PORT (default 8765) and is
published by `tailscale serve --tcp` ONLY to your tailnet, same as sshd. No password. Whole machine by default (FS_ROOT=/); set FS_ROOT to confine,
FS_ENABLED=0 to turn off. Endpoints: /fs/ping /fs/list /fs/read /fs/write /fs/op (see fsd.py header). Used by the tgstorage "Machines" page.
Mutating calls need header `X-Requested-With: fsd` (blocks malicious web pages from firing requests at your tailnet name); Host must be an IP / short name / *.ts.net.

Auto port proxy (health.py): any app that starts listening on a local TCP port is instantly reachable on the SAME public URL under a
path prefix, no config, no password, no restart:
    your app on 8097  ->  https://<public-url>/8097/
    your app on 4533  ->  https://<public-url>/4533/
    your app on 8977  ->  https://<public-url>/8977/
HTTP (all methods, streaming/SSE/large uploads+downloads) and WebSocket/Upgrade are supported. Ports are discovered live from
/proc/net/tcp, the dashboard "/" lists every open port as a clickable link. Redirects (Location) are rewritten to keep the /<port>/ prefix.
Apps that emit absolute paths (/static/app.js, /socket.io/): the request is routed by the Referer (/<port>/...) or by the `hp_port`
cookie set on your last /<port>/ visit, so most apps work without any base-path setting. (Apps that support a base path, e.g. --base-url /8097, are still the most robust.)
Never proxied (blocked): PORT (this server), 2222 (sshd), 1055 (tailscale socks), FS_PORT (file API). Extra: PROXY_BLOCK=3306,5432.
Headers sent to your app: Host=localhost:<port>, X-Forwarded-Host/Proto/For, X-Forwarded-Prefix=/<port>.
Password (optional): set env PROXY_PASSWORD=yourpass and EVERY /<port>/ route (HTTP, WebSocket, absolute-path fallback) asks for it.
  Browser: Basic-auth prompt (user name = anything, password = PROXY_PASSWORD), then a 'hp_auth' cookie keeps you logged in for all ports.
  Scripts/APIs: `curl -u x:yourpass https://<url>/8097/`  or  header `X-Proxy-Password: yourpass`.
  The credentials are stripped before the request reaches your app. /health stays open (self-ping) and the dashboard "/" stays open (read-only).
  PROXY_PASSWORD unset/empty = no password (anyone with the URL can open any of your ports; use PROXY_BLOCK for ports that must stay private).

Backup / restore (backup.py): Telegram backup server through the `tgbak` client; rclone is gone. ON as soon as TGBAK_TOKEN is set
(BACKUP_ENABLED=0 turns it off). Every error is logged to /var/log/hermes-backup.log and skipped.
  - Every BACKUP_INTERVAL (default 600 s) each folder directly under BACKUP_PATHS (default /root /home /opt /srv /usr/local /var/www) is a "unit".
    Only units that changed are packed (tar | zstd, streamed straight into `tgbak backup -`, nothing is written to disk) and uploaded under a NEW
    name <NAME>__<unit>__<time>. A small manifest <NAME>__manifest__<time>.json (uploaded last) says which upload is current for each unit,
    plus the apt packages you installed. Telegram cannot overwrite, so old versions just stay unused there.
  - Crash / redeploy with a wiped disk (no /var/lib/hermes-backup/restored marker): the newest manifest of THIS NAME is found with `tgbak list`,
    every unit is streamed back with `tgbak restore <file> --stdout | zstd -d | tar x` (SHA-256 checked; if the backup server restarted it re-fetches
    from Telegram by itself), then the apt packages are reinstalled. Backups start only after the restore finished; if the server is unreachable at
    boot nothing is backed up and the restore is retried every cycle, so an empty box can never replace a good backup.
  - TWO DEPLOYMENTS, NO CONFLICT: every file and manifest carries the box's own BACKUP_NAME and a box only ever restores its own. The name is
    BACKUP_NAME, else TAILSCALE_HOSTNAME, else the first label of the public URL (PUBLIC_URL / RENDER_EXTERNAL_URL / KOYEB_PUBLIC_DOMAIN), else the
    platform service name. It is printed at boot ("backup: name='...'"), shown on the dashboard and must stay the same across redeploys of one
    deployment. Both deployments may share the same token. Do NOT give two deployments the same BACKUP_NAME.
  - By hand over ssh: `tgbak list`, `tgbak restore <name> -o /dir` (the client is symlinked to /usr/local/bin/tgbak, config is re-created at boot).
  - Check the server + client output format once after deploying: `python3 /app/backup.py --selftest` (prints PASS or FAIL).
  - Running databases (postgres/mysql) are copied live = may be inconsistent; stop them or dump to a file inside a backed-up folder.
