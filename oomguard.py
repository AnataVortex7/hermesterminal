#!/usr/bin/env python3
"""OOM guard v3: when free RAM (of the cgroup limit, or of the real machine on a microVM) drops below OOM_FREE_PCT (default 10), SIGKILL the biggest
non-protected process and tell whoever ran it (message goes down the victim's stderr/stdout, i.e. the SSH session).

Why v2 reacts faster WITHOUT using more CPU/RAM:
  * the fast loop reads only memory.current (1 tiny pread). memory.stat (page-cache subtraction) is read
    only when memory.current is already above the trigger (current is an upper bound of "used").
  * adaptive sleep: far from the trigger -> sleeps long (cheap), close to it -> polls every OOM_POLL_MS (default 3 ms).
    sleep = headroom / OOM_RATE_MB (assumed worst-case allocation speed), clamped to [OOM_POLL_MS, OOM_MAX_POLL_MS].
  * after a kill there is no fixed 150 ms nap: it re-checks every 2 ms and kills the next biggest at once if still above trigger.
  * a process killed <1 s ago that is still dying is skipped, so the NEXT biggest is killed (old code did nothing for 2 s).
  * lag_ms in the kill record = how late the guard woke up. Big lag (>100 ms) means the container's CPU quota throttled the guard."""
import os, sys, time, signal, gc

FREE_PCT = float(os.environ.get("OOM_FREE_PCT", 10))
MIN_S = float(os.environ.get("OOM_POLL_MS", 3)) / 1000
MAX_S = float(os.environ.get("OOM_MAX_POLL_MS", 100)) / 1000
RATE = float(os.environ.get("OOM_RATE_MB", 3000)) * 1048576       # assumed worst-case allocation speed, bytes/s
STATE = os.environ.get("OOM_STATE", "/run/oomguard.json")
PIDFILE = os.environ.get("OOM_PIDFILE", "/run/oomguard.pid")
LOG = os.environ.get("OOM_LOG", "/var/log/oomguard.log")
FORCE_LIMIT = int(os.environ.get("OOM_LIMIT_BYTES", 0))
PAGE = os.sysconf("SC_PAGE_SIZE")
SELF = os.getpid()
MEMINFO = os.environ.get("OOM_MEMINFO", "/proc/meminfo")      # (test hook)
PROTECT_NAMES = {"tailscaled", "tailscale", "sshd"}
# exact script paths only. (A substring test protected ANY command line that merely contained "start.sh" or "health.py",
# e.g. the user's own `bash start.sh`, so the guard skipped the very process that was eating the RAM.)
PROTECT_SCRIPTS = {"/app/start.sh", "/app/health.py", "/app/oomguard.py"}

def rd(p):
    try:
        with open(p) as f: return f.read()
    except Exception: return None

if os.path.exists("/sys/fs/cgroup/memory.current"):
    CUR, STAT, MAX = "/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory.stat", "/sys/fs/cgroup/memory.max"
    KEYS = (b"\ninactive_file ", b"\nactive_file ")
elif os.path.exists("/sys/fs/cgroup/memory/memory.usage_in_bytes"):
    CUR, STAT, MAX = ("/sys/fs/cgroup/memory/memory.usage_in_bytes", "/sys/fs/cgroup/memory/memory.stat",
                      "/sys/fs/cgroup/memory/memory.limit_in_bytes")
    KEYS = (b"\ntotal_inactive_file ", b"\ntotal_active_file ")
else:
    CUR = STAT = MAX = None
    KEYS = ()

def meminfo_total():
    try:
        for ln in open(MEMINFO):
            if ln.startswith("MemTotal:"): return int(ln.split()[1]) * 1024
    except Exception: pass
    return 0

def limit():
    """-> (mode, limit_bytes). mode "cg": measure the cgroup working set. mode "sys": measure MemTotal-MemAvailable.
    The limit is the SMALLEST of: OOM_LIMIT_BYTES / RAM_LIMIT_MB, the cgroup limit, the real RAM the kernel sees (MemTotal), default 512 MB
    when nothing is visible. On a microVM platform (Koyeb/Firecracker/Fly) the cgroup says "max" and MemTotal IS the plan (~440 MB of a 512 MB
    plan): the old code assumed a fixed 512 MB there, so the box hit the real wall first and the guard never fired = the crashes."""
    total = meminfo_total()
    cand = None
    if FORCE_LIMIT: cand = FORCE_LIMIT
    else:
        try:
            env = float(os.environ.get("RAM_LIMIT_MB") or 0)
            if env: cand = int(env * 1048576)
        except ValueError: pass
    if cand is None and CUR:
        try:
            v = int(rd(MAX))
            if 0 < v < 1 << 60: cand = v
        except Exception: pass
    if cand is None:
        cand = 512 * 1048576
    if total and total < cand:
        return "sys", total          # the machine itself is smaller than the plan we were told: it is the real wall
    return "cg", cand

def rss_list():
    """[(rss_bytes, pid)] biggest first."""
    out = []
    for e in os.scandir("/proc"):
        n = e.name
        if n.isdigit():
            try:
                fd = os.open(f"/proc/{n}/statm", os.O_RDONLY)
                try: s = os.read(fd, 128)
                finally: os.close(fd)
                out.append((int(s.split()[1]) * PAGE, int(n)))
            except Exception: pass
    out.sort(reverse=True)
    return out

MODE = "cg"
if CUR:
    fc, fs = os.open(CUR, os.O_RDONLY), os.open(STAT, os.O_RDONLY)
else:
    fc = fs = None
try: fm = os.open(MEMINFO, os.O_RDONLY)
except Exception: fm = None
MIN_S_CFG = MIN_S

def sys_used():                      # MemTotal - MemAvailable (page cache already excluded by the kernel), one tiny pread
    d = os.pread(fm, 4096, 0)
    t = d.find(b"MemTotal:"); a = d.find(b"MemAvailable:")
    tv = int(d[t + 9: d.find(b"\n", t)].split()[0]); av = int(d[a + 13: d.find(b"\n", a)].split()[0])
    return (tv - av) * 1024

def raw():                           # upper bound of "used" (includes page cache): one tiny pread
    if MODE == "sys": return sys_used()
    if fc is not None: return int(os.pread(fc, 32, 0))
    return sum(r for r, _ in rss_list())

def cache():                         # reclaimable page cache; only read when raw() is already above the trigger
    if MODE == "sys" or fc is None: return 0
    d, n = os.pread(fs, 16384, 0), 0
    for k in KEYS:
        i = d.find(k)
        if i >= 0:
            j = d.find(b"\n", i + 1)
            n += int(d[i + len(k): j if j >= 0 else None])
    return n

def ppid(pid):
    s = rd(f"/proc/{pid}/stat")
    try: return int(s[s.rindex(")") + 2:].split()[1])
    except Exception: return 0

def comm(pid): return (rd(f"/proc/{pid}/comm") or "").strip()
def cmd(pid): return (rd(f"/proc/{pid}/cmdline") or "").replace("\0", " ").strip()

def protected(pid):
    if pid in (SELF, 1): return True
    if comm(pid) in PROTECT_NAMES: return True
    argv = (rd(f"/proc/{pid}/cmdline") or "").split("\0")[:3]      # [interpreter, script, ...] or [script, ...]
    return any(a in PROTECT_SCRIPTS for a in argv)

def ancestors(pid):
    out, n = [], 0
    while pid > 1 and n < 12:
        out.append(pid); pid = ppid(pid); n += 1
    return out

def notify(pid, msg):
    data = (msg + "\r\n").encode()
    for p in ancestors(pid):
        if p != pid and protected(p): continue
        for fd in (2, 1):
            try: tgt = os.readlink(f"/proc/{p}/fd/{fd}")
            except Exception: continue
            if tgt.startswith("pipe:") or tgt.startswith("/dev/pts/") or tgt == "/dev/tty":
                try:
                    h = os.open(f"/proc/{p}/fd/{fd}", os.O_WRONLY | os.O_NONBLOCK | os.O_NOCTTY)
                    try: os.write(h, data)
                    finally: os.close(h)
                    return True
                except Exception: pass
    return False

def record(entry):
    import json                      # lazy: keeps the idle guard ~1 MB smaller
    try:
        old = json.loads(rd(STATE) or "[]")
    except Exception: old = []
    old = ([entry] + old)[:10]
    try:
        with open(STATE + ".tmp", "w") as f: json.dump(old, f)
        os.replace(STATE + ".tmp", STATE)
        with open(LOG, "a") as f: f.write(json.dumps(entry) + "\n")
    except Exception: pass

def mb(b): return f"{b / 1048576:.0f} MB"

def main():
    try: open("/proc/self/oom_score_adj", "w").write("-1000")
    except Exception: pass
    try: os.nice(-10)
    except Exception: pass
    try: open(PIDFILE, "w").write(str(SELF))
    except Exception: pass
    global MODE, MIN_S
    MODE, lim = limit()
    lim_at, recent, lagmax, lag_at = time.monotonic(), {}, 0.0, time.monotonic()
    MIN_S = max(MIN_S_CFG, 0.05) if (MODE == "cg" and fc is None) else MIN_S_CFG   # /proc scan is costly: never poll that one faster than 50 ms
    trig = lim * (1 - FREE_PCT / 100)
    print(f"oomguard v3: limit {mb(lim)} (measured as {'whole machine MemTotal-MemAvailable' if MODE == 'sys' else 'cgroup working set' if fc is not None else 'sum of process RSS'}), "
          f"kill when free < {FREE_PCT}% (used > {mb(trig)}), poll {MIN_S*1000:.0f}-{MAX_S*1000:.0f} ms adaptive", flush=True)
    gc.collect(); gc.freeze(); gc.disable()          # no GC pauses; the loop allocates no cycles
    sleep, mono = time.sleep, time.monotonic

    def measure():
        r = raw()
        return r - cache() if r > trig else r

    while True:
        try: u = measure()
        except Exception: sleep(1); continue
        if u > trig:
            now = time.time()
            prot, killed = set(ancestors(SELF)), False
            for rss, pid in rss_list():
                if not rss: break
                if pid in prot or recent.get(pid, 0) > now - 1 or protected(pid): continue
                name, c = comm(pid), cmd(pid)
                free = max(lim - u, 0)
                msg = (f"[OOMGUARD] RAM almost full: only {mb(free)} ({free / lim * 100:.1f}%) free of {mb(lim)}. "
                       f"Killed PID {pid} ({name}, using {mb(rss)}): {c[:200]} . "
                       f"Your command was stopped to keep the server alive (exit code 137). Use less memory or run it in smaller pieces.")
                ok = notify(pid, msg)
                try: os.kill(pid, signal.SIGKILL)
                except Exception: pass
                recent[pid] = now
                record({"t": time.strftime("%Y-%m-%d %H:%M:%S"), "pid": pid, "name": name, "cmd": c[:200],
                        "rss": rss, "free_pct": round(free / lim * 100, 1), "notified": ok,
                        "lag_ms": round(lagmax * 1000)})
                print(msg + f" [guard lag {lagmax*1000:.0f} ms]", flush=True)
                killed = True
                break
            if not killed:
                sleep(0.02)                              # nothing killable right now: don't spin
                continue
            end = mono() + 0.2                           # wait for the memory to come back, re-check every 2 ms
            while mono() < end:
                sleep(0.002)
                try:
                    if measure() <= trig: break
                except Exception: break
            for p in [p for p, t in recent.items() if t < now - 5]: del recent[p]
            continue
        s = (trig - u) / RATE
        s = MIN_S if s < MIN_S else MAX_S if s > MAX_S else s
        t0 = mono(); sleep(s); lag = mono() - t0 - s
        if lag > lagmax or mono() - lag_at > 30: lagmax, lag_at = max(lag, 0.0), mono()
        if mono() - lim_at > 5: (MODE, lim), lim_at = limit(), mono(); trig = lim * (1 - FREE_PCT / 100)

if __name__ == "__main__":
    main()
