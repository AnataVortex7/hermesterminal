#!/usr/bin/env python3
"""Backup / restore through the Telegram backup server (tgbak client). rclone is no longer used.

No token is stored in the code: set TGBAK_TOKEN (backup is OFF without it).
  TGBAK_URL       backup server (default: the koyeb server you gave)
  TGBAK_TOKEN     bk_tok_...    (required; BACKUP_TOKEN is accepted as an alias)
  BACKUP_NAME     name of THIS box on the server. Must be different on every deployment that shares the token.
                  Default (auto): TAILSCALE_HOSTNAME -> host of the public URL -> service name from the platform -> hostname.
  BACKUP_INTERVAL seconds between checks (default 600). Telegram keeps every upload, so very short intervals just add files.
  BACKUP_PATHS    space/comma separated (default: /root /home /opt /srv /usr/local /var/www)  - missing paths are skipped
  BACKUP_EXCLUDES extra exclude patterns (fnmatch on the full path; a pattern without "/" matches the file name)
  BACKUP_ZSTD_LEVEL (default 3)   BACKUP_APT=0 (skip apt package list)   BACKUP_ENABLED=0 (turn off)   BACKUP_FORCE_RESTORE=1
  BACKUP_STATE_DIR (default /var/lib/hermes-backup)
  python3 backup.py --selftest   upload / list / restore a tiny file to prove the server and the client output format work

How it works
  * The paths are split into "units" = every direct child directory of each path (+ one unit for the loose files of that path).
  * Every cycle each unit is fingerprinted (path/mode/owner/size/mtime). ONLY units whose fingerprint changed are re-packed
    (tar | zstd, streamed straight into `tgbak backup -`, no temp file on disk) and uploaded under a NEW name <NAME>__<unit>__<time>.
  * A small manifest <NAME>__manifest__<time>.json says which upload is the current one for every unit (+ the apt package list).
    The manifest is uploaded LAST, so a crash in the middle of a cycle leaves the previous consistent set untouched.
    Telegram cannot overwrite, so old versions simply stay unused there.
  * Restore (fresh box = no marker in BACKUP_STATE_DIR): find the newest manifest OF THIS NAME in `tgbak list`, stream every unit with
    `tgbak restore <file> --stdout | zstd -d | tar x` (the client verifies SHA-256; if the server restarted it re-fetches from Telegram itself).
  * Two deployments with the same token never touch each other: every file and manifest carries the box's own BACKUP_NAME.
  * Safety: backups start only after the restore finished. If the server is unreachable at boot nothing is backed up (retry every cycle),
    so a broken start can never replace a good backup with an empty box. A unit that failed to restore is never overwritten.
"""
import os, sys, re, json, time, hashlib, subprocess, shutil, fnmatch, stat, socket, urllib.request
from urllib.parse import urlparse

E = os.environ.get

# ---- no token is built in: set TGBAK_TOKEN in the environment (backup stays off until then) ----
DEFAULT_URL = "https://dangerous-pet-mpsc-7c9b4b98.koyeb.app"

URL = (E("TGBAK_URL") or DEFAULT_URL).strip().rstrip("/")
TOKEN = (E("TGBAK_TOKEN") or E("BACKUP_TOKEN") or "").strip()
CLIENT = E("TGBAK_BIN") or "/app/tgbak"
try:
    INTERVAL = max(30, int(float(E("BACKUP_INTERVAL") or 600)))
except ValueError:
    INTERVAL = 600
PATHS = [os.path.normpath(p) for p in (E("BACKUP_PATHS") or "/root /home /opt /srv /usr/local /var/www").replace(",", " ").split() if p]
EXCLUDES = ["/root/.cache", "/root/.config/tgbak.json", "/root/.config/rclone", "/root/.npm/_cacache", "/root/.npm/_logs",
            "/root/.local/share/Trash",
            "/usr/local/bin/tailscale", "/usr/local/bin/tailscaled", "/usr/local/bin/tgbak",
            "/usr/local/bin/free", "/usr/local/bin/nproc", "/usr/local/bin/uptime",
            "/usr/local/bin/top", "/usr/local/bin/df", "/usr/local/bin/lscpu",    # symlinks to cgshim.py, owned by the image
            "__pycache__", "*.pyc"]
EXCLUDES += [x for x in (E("BACKUP_EXCLUDES") or "").replace(",", " ").split() if x]
LEVEL = E("BACKUP_ZSTD_LEVEL") or "3"
STATE = E("BACKUP_STATE_DIR") or "/var/lib/hermes-backup"
LOG = E("BACKUP_LOG") or "/var/log/hermes-backup.log"
STATUS = E("BACKUP_STATUS") or "/run/hermes-backup.json"
BASE_MANUAL = "/usr/share/hermes-base-manual.txt"          # written by the Dockerfile
USE_APT = (E("BACKUP_APT", "1") or "1").lower() not in ("0", "false", "no", "off")
ZSTD = shutil.which("zstd") is not None
EXT = ".tar.zst" if ZSTD else ".tar.gz"
NICE = ["nice", "-n", "19"] + (["ionice", "-c3"] if shutil.which("ionice") else [])


def _clean(s):
    return re.sub(r"[^A-Za-z0-9._-]+", "-", s).strip("-._")[:48]


def derive_name():
    """Unique, STABLE id of this deployment (must survive a redeploy, differ between two deployments)."""
    n = _clean(E("BACKUP_NAME") or "")
    if n:
        return n
    n = _clean(E("TAILSCALE_HOSTNAME") or "")
    if n:
        return n
    url = E("PUBLIC_URL") or E("RENDER_EXTERNAL_URL") or (("https://" + E("KOYEB_PUBLIC_DOMAIN")) if E("KOYEB_PUBLIC_DOMAIN") else "")
    host = urlparse(url).hostname if url else ""
    if host:
        return _clean(host.split(".")[0] if host.count(".") >= 2 else host)
    for k in ("KOYEB_SERVICE_NAME", "KOYEB_APP_NAME", "RENDER_SERVICE_NAME", "RAILWAY_SERVICE_NAME", "FLY_APP_NAME", "HOSTNAME"):
        n = _clean(E(k) or "")
        if n:
            return n
    return _clean(socket.gethostname()) or "hermes-cloud"


NAME = derive_name()

st = {"state": "starting", "remote": urlparse(URL).hostname, "name": NAME, "last_ok": None, "last_error": None, "units": 0,
      "uploaded": 0, "bytes": 0, "restored": None, "pending": [], "next": None}


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + (msg.replace(TOKEN, "bk_tok_***") if TOKEN else msg)
    print(line, flush=True)
    try:
        if os.path.exists(LOG) and os.path.getsize(LOG) > 1_000_000:
            os.replace(LOG, LOG + ".1")
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


def status(**kw):
    st.update(kw)
    try:
        tmp = STATUS + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f)
        os.replace(tmp, STATUS)
    except Exception:
        pass


# ---------------- tgbak client ----------------
def ensure_client():
    """download the client from the backup server (refreshed at every boot; the copy baked into the image is the fallback)"""
    try:
        req = urllib.request.Request(URL + "/hapi/rclone/client", headers={"User-Agent": "hermes-backup"})
        data = urllib.request.urlopen(req, timeout=60).read()
        if len(data) > 2000 and b"tgbak" in data:
            tmp = CLIENT + ".new"
            with open(tmp, "wb") as f:
                f.write(data)
            os.chmod(tmp, 0o755)
            os.replace(tmp, CLIENT)
    except Exception as e:
        log(f"tgbak client download failed ({str(e)[:100]}), using the existing copy")
    if not os.path.exists(CLIENT):
        return False
    try:                                              # so `tgbak list` / `tgbak restore` also work by hand over ssh
        if not os.path.lexists("/usr/local/bin/tgbak"):
            os.symlink(CLIENT, "/usr/local/bin/tgbak")
    except Exception:
        pass
    return True


def tg(*args, stdin=None, timeout=600, out=subprocess.PIPE):
    """run the tgbak client -> (rc, stdout_bytes, stderr_text)"""
    try:
        r = subprocess.run(NICE + [sys.executable, CLIENT, *args], input=stdin, stdout=out, stderr=subprocess.PIPE, timeout=timeout)
        return r.returncode, (r.stdout or b""), r.stderr.decode("utf-8", "replace")
    except Exception as e:
        return 99, b"", str(e)


def tg_init():
    rc, _, err = tg("init", URL, TOKEN, timeout=120)
    if rc != 0:
        log(f"tgbak init failed (server unreachable or token rejected): {err.strip()[-200:]}")
    return rc == 0


def tg_list():
    """text of `tgbak list`, None if the server could not be reached"""
    rc, out, err = tg("list", timeout=300)
    if rc != 0:
        log(f"tgbak list failed: {err.strip()[-200:]}")
        return None
    return out.decode("utf-8", "replace")


def tg_put_bytes(data, remote_name):
    rc, _, err = tg("backup", "-", "--name", remote_name, stdin=data, timeout=900)
    if rc != 0:
        log(f"upload of {remote_name} failed: {err.strip()[-200:]}")
    return rc == 0


# ---------------- units / fingerprints ----------------
def excluded(p):
    base = os.path.basename(p)
    for pat in EXCLUDES:
        if fnmatch.fnmatchcase(base if "/" not in pat else p, pat):
            return True
    return False


def safe(path):
    return path.strip("/").replace("/", "_")[:40] + "-" + hashlib.md5(path.encode()).hexdigest()[:8]


def enumerate_units():
    units, seen = [], set()
    for base in PATHS:
        if not os.path.isdir(base) or os.path.islink(base):
            continue
        has_files = False
        try:
            names = sorted(os.listdir(base))
        except OSError:
            continue
        for n in names:
            p = os.path.join(base, n)
            if excluded(p):
                continue
            try:
                s = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISDIR(s.st_mode):
                units.append({"name": safe(p) + EXT, "base": safe(p), "kind": "dir", "path": p})
            elif stat.S_ISREG(s.st_mode) or stat.S_ISLNK(s.st_mode):
                has_files = True
        if has_files:
            units.append({"name": safe(base) + "-files" + EXT, "base": safe(base) + "-files", "kind": "files", "path": base})
    out = []
    for u in units:
        if u["name"] not in seen:
            seen.add(u["name"])
            out.append(u)
    return out


def walk_unit(u):
    if u["kind"] == "files":
        for n in sorted(os.listdir(u["path"])):
            p = os.path.join(u["path"], n)
            if excluded(p):
                continue
            try:
                s = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISREG(s.st_mode) or stat.S_ISLNK(s.st_mode):
                yield p, s
        return
    top = u["path"]
    s0 = os.lstat(top)
    yield top, s0
    dev = s0.st_dev
    for root, dirs, files in os.walk(top, followlinks=False):
        keep = []
        for d in sorted(dirs):
            p = os.path.join(root, d)
            if excluded(p):
                continue
            try:
                s = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISLNK(s.st_mode):
                yield p, s
            elif s.st_dev == dev:                    # never cross into another filesystem / mount
                yield p, s
                keep.append(d)
        dirs[:] = keep
        for f in sorted(files):
            p = os.path.join(root, f)
            if excluded(p):
                continue
            try:
                s = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISREG(s.st_mode) or stat.S_ISLNK(s.st_mode):
                yield p, s


def fingerprint(u, listfile):
    h = hashlib.sha1()
    n = 0
    with open(listfile, "wb") as lf:
        for p, s in walk_unit(u):
            if stat.S_ISLNK(s.st_mode):
                try:
                    extra = os.readlink(p)
                except OSError:
                    extra = ""
            elif stat.S_ISREG(s.st_mode):
                extra = f"{s.st_size}:{int(s.st_mtime)}"      # whole seconds: tar keeps seconds, so a restored box matches
            else:
                extra = ""
            h.update(f"{p}\0{s.st_mode:o}\0{s.st_uid}\0{s.st_gid}\0{extra}\n".encode("utf-8", "surrogateescape"))
            lf.write(p.lstrip("/").encode("utf-8", "surrogateescape") + b"\0")
            n += 1
    return h.hexdigest(), n


def stream_upload(listfile, remote_name, logf):
    """tar | zstd | tgbak backup -   (nothing is written to disk). -> uploaded bytes, or raises"""
    comp = ["zstd", "-q", f"-{LEVEL}", "-T1"] if ZSTD else ["gzip", "-n", "-6"]
    errf = open(logf, "wb")
    tar = zc = up = None
    size = 0
    try:
        tar = subprocess.Popen(NICE + ["tar", "--null", "--no-recursion", "--numeric-owner", "-C", "/", "-T", listfile, "-cpf", "-"],
                               stdout=subprocess.PIPE, stderr=errf)
        zc = subprocess.Popen(NICE + comp, stdin=tar.stdout, stdout=subprocess.PIPE, stderr=errf)
        tar.stdout.close()
        up = subprocess.Popen(NICE + [sys.executable, CLIENT, "backup", "-", "--name", remote_name],
                              stdin=subprocess.PIPE, stdout=errf, stderr=errf)
        try:
            while True:
                chunk = zc.stdout.read(1 << 20)
                if not chunk:
                    break
                up.stdin.write(chunk)
                size += len(chunk)
            up.stdin.close()
        except (BrokenPipeError, OSError):
            pass
        up.wait(timeout=7200)
        zc.wait()
        tar.wait()
        ok = tar.returncode in (0, 1) and zc.returncode == 0 and up.returncode == 0   # tar rc 1 = "file changed while reading": fine
        if not ok:
            errf.flush()
            tail = open(logf, "rb").read()[-300:].decode("utf-8", "replace").strip()
            raise RuntimeError(f"tar={tar.returncode} compress={zc.returncode} tgbak={up.returncode} {tail}")
        return size
    finally:
        for p in (up, zc, tar):
            if p and p.poll() is None:
                p.kill()
        errf.close()


# ---------------- apt package list ----------------
def apt_extra():
    """manually installed apt packages that are not part of the base image"""
    try:
        cur = set(subprocess.run(["apt-mark", "showmanual"], capture_output=True, text=True, timeout=60).stdout.split())
    except Exception:
        return None
    try:
        base = set(open(BASE_MANUAL).read().split())
    except Exception:
        base = set()
    return sorted(cur - base)


def apt_installed():
    try:
        out = subprocess.run(["dpkg-query", "-W", "-f", "${Package} ${Status}\n"], capture_output=True, text=True, timeout=60).stdout
        return {l.split()[0] for l in out.splitlines() if l.endswith("install ok installed")}
    except Exception:
        return set()


APT_FAILED = {}          # package -> tries; kept in the saved list for 3 tries so a flaky mirror does not erase it


def apt_restore(pkgs):
    missing = [p for p in pkgs if p not in apt_installed()]
    if not missing or not shutil.which("apt-get"):
        return
    log(f"apt: installing {len(missing)} package(s): {' '.join(missing)[:200]}")
    env = dict(os.environ, DEBIAN_FRONTEND="noninteractive")
    run = lambda a, t=1800: subprocess.run(NICE + a, env=env, capture_output=True, timeout=t)
    try:
        run(["apt-get", "update"], 300)
        r = run(["apt-get", "install", "-y", "--no-install-recommends", *missing])
        if r.returncode != 0:
            log("apt: batch install failed, trying one by one")
            for p in missing:
                if run(["apt-get", "install", "-y", "--no-install-recommends", p]).returncode != 0:
                    APT_FAILED[p] = APT_FAILED.get(p, 0) + 1
                    log(f"apt: skipped {p}")
    except Exception as e:
        log(f"apt: error, skipped ({e})")
        for p in missing:
            APT_FAILED[p] = APT_FAILED.get(p, 0) + 1


# ---------------- manifest ----------------
# HASHES: unit name -> {"h": fingerprint, "r": remote file name}      APT: saved package list
HASHES, PENDING, GAVE_UP, TRIES = {}, set(), set(), {}
APT = []
STATE_FLAGS = {"dirty": False, "gen": 0, "man_fail": 0}


def next_gen():
    STATE_FLAGS["gen"] = max(int(time.time()), STATE_FLAGS["gen"] + 1)
    return STATE_FLAGS["gen"]


MAN_RE = re.compile(r"(?<![\w.\-])" + re.escape(NAME) + r"__manifest__(\d+)\.json")


def manifest_gens(listing):
    return sorted({int(m.group(1)) for m in MAN_RE.finditer(listing)}, reverse=True)


def load_manifest(gens):
    for g in gens[:5]:                                 # newest first; an unreadable one falls back to the one before
        rc, out, err = tg("restore", f"{NAME}__manifest__{g}.json", "--stdout", timeout=300)
        try:
            m = json.loads(out.decode("utf-8"))
            if rc == 0 and isinstance(m.get("units"), dict):
                return m
        except Exception:
            pass
        log(f"manifest {g} unreadable: {err.strip()[-150:]}")
    return None


def save_hashes():
    try:
        os.makedirs(STATE, exist_ok=True)
        with open(os.path.join(STATE, "hashes.json"), "w") as f:
            json.dump(HASHES, f)
    except Exception:
        pass


def upload_manifest():
    g = next_gen()
    body = json.dumps({"v": 2, "name": NAME, "gen": g, "ts": time.strftime("%F %T"), "units": HASHES, "apt": APT}).encode()
    ok = tg_put_bytes(body, f"{NAME}__manifest__{g}.json")
    STATE_FLAGS["dirty"] = not ok
    return ok


# ---------------- restore ----------------
def restore_unit(remote):
    dec = ["zstd", "-dc"] if remote.endswith(".zst") else ["gzip", "-dc"]
    try:
        p1 = subprocess.Popen(NICE + [sys.executable, CLIENT, "restore", remote, "--stdout"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        p2 = subprocess.Popen(dec, stdin=p1.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        p1.stdout.close()
        p3 = subprocess.Popen(["tar", "-C", "/", "-xpf", "-", "--numeric-owner"], stdin=p2.stdout, stderr=subprocess.PIPE)
        p2.stdout.close()
        err = p3.communicate(timeout=3600)[1].decode("utf-8", "replace")
        p2.wait()
        e1 = p1.stderr.read().decode("utf-8", "replace")
        p1.wait()
        if err.strip():
            log(f"restore {remote}: tar said: {err.strip()[-200:]}")
        if p1.returncode != 0 or p2.returncode != 0:
            log(f"restore {remote}: download failed: {e1.strip()[-200:]}")
        return p1.returncode == 0 and p2.returncode == 0   # download (SHA-256 checked by the client) + decompress intact; tar warnings tolerated
    except Exception as e:
        log(f"restore {remote} failed: {e}")
        return False


def restore_pending(man_units):
    for key in sorted(PENDING):
        ent = man_units.get(key)
        if not ent or restore_unit(ent["r"]):
            PENDING.discard(key)
            if ent:
                HASHES[key] = ent
            continue
        TRIES[key] = TRIES.get(key, 0) + 1
        if TRIES[key] >= 3:
            log(f"restore: giving up on {key} after 3 tries (kept as is in the manifest, never overwritten)")
            PENDING.discard(key)
            GAVE_UP.add(key)
            HASHES[key] = ent


MANIFEST_UNITS = {}


def do_restore():
    """-> True when finished (even with skipped units), False when the server is unreachable (retry next cycle)"""
    global APT
    if not tg_init():
        return False
    listing = tg_list()
    if listing is None:
        return False
    status(state="restoring")
    gens = manifest_gens(listing)
    man = None
    if gens:
        man = load_manifest(gens)
        if man is None:
            STATE_FLAGS["man_fail"] += 1
            if STATE_FLAGS["man_fail"] < 3:                # never start "fresh" because of one bad download
                return False
            log("restore: manifest unreadable 3 times -> starting fresh (old uploads stay on Telegram)")
    if man is None:
        log(f"restore: no backup named '{NAME}' on the server -> fresh start")
    else:
        MANIFEST_UNITS.clear()
        MANIFEST_UNITS.update(man["units"])
        APT = list(man.get("apt") or [])
        PENDING.update(MANIFEST_UNITS)
        log(f"restore: {len(PENDING)} unit(s) of '{NAME}' (manifest {man.get('gen')}, {man.get('ts')})")
        restore_pending(MANIFEST_UNITS)
        save_hashes()
        if USE_APT and APT:
            apt_restore(APT)
        try:
            os.sync()
        except Exception:
            pass
    if PENDING:
        status(pending=sorted(PENDING))
    os.makedirs(STATE, exist_ok=True)
    open(os.path.join(STATE, "restored"), "w").write(time.strftime("%F %T"))
    status(restored=time.strftime("%F %T"))
    log("restore: done")
    return True


# ---------------- backup ----------------
def backup_cycle():
    global APT
    status(state="backing-up")
    tmpd = os.path.join(STATE, "tmp")
    shutil.rmtree(tmpd, ignore_errors=True)
    os.makedirs(tmpd, exist_ok=True)
    if not tg_init():
        status(state="error", last_error="backup server not reachable (retry next cycle)")
        return
    units = enumerate_units()
    names = {u["name"] for u in units}
    up = bytes_ = errors = 0
    changed = STATE_FLAGS["dirty"]
    for u in units:
        if u["name"] in PENDING or u["name"] in GAVE_UP:
            continue                                  # not restored: never replace the remote copy with a partial local one
        lst = os.path.join(tmpd, "list")
        try:
            h, n = fingerprint(u, lst)
        except Exception as e:
            log(f"skip {u['path']}: {e}")
            continue
        if HASHES.get(u["name"], {}).get("h") == h or n == 0:
            continue
        remote = f"{NAME}__{u['base']}__{next_gen()}{EXT}"
        try:
            size = stream_upload(lst, remote, os.path.join(tmpd, "up.log"))
            HASHES[u["name"]] = {"h": h, "r": remote}
            changed = True
            up += 1
            bytes_ += size
            log(f"uploaded {u['path']} ({n} entries, {size // 1024} KB) as {remote}")
        except Exception as e:
            errors += 1
            log(f"backup of {u['path']} skipped: {str(e)[:300]}")
    gone = [k for k in HASHES if k not in names and k not in GAVE_UP and k not in PENDING]
    if gone and not names:
        log("refusing to drop units: nothing found locally (looks like a broken mount)")
    else:
        for k in gone:                                  # deleted on the box -> not in the next manifest
            HASHES.pop(k, None)
            changed = True
            log(f"unit {k} no longer on the box -> removed from the manifest")
    if USE_APT:
        extra = apt_extra()
        if extra is not None:
            for p, t in list(APT_FAILED.items()):          # retry packages that failed to install, max 3 times
                if p in apt_installed():
                    APT_FAILED.pop(p)
                elif t < 3:
                    apt_restore([p])
            keep = sorted(set(extra) | {p for p, t in APT_FAILED.items() if t < 3})
            if keep != APT:
                APT = keep
                changed = True
    save_hashes()
    if changed:
        if not upload_manifest():
            errors += 1
    shutil.rmtree(tmpd, ignore_errors=True)
    status(state="ok" if errors == 0 else "partial", units=len(units), uploaded=up, bytes=bytes_,
           last_ok=time.strftime("%F %T") if errors == 0 else st["last_ok"], pending=sorted(PENDING),
           last_error=None if errors == 0 else f"{errors} problem(s), see {LOG}")


def selftest():
    print(f"name={NAME} url={URL}")
    if not TOKEN:
        print("FAIL: TGBAK_TOKEN not set")
        return 1
    if not ensure_client() or not tg_init():
        print("FAIL: client or init")
        return 1
    payload = f"hermes-selftest {time.time()}".encode()
    rn = f"{NAME}__selftest__{int(time.time())}.txt"
    if not tg_put_bytes(payload, rn):
        print("FAIL: upload")
        return 1
    listing = tg_list() or ""
    if rn not in listing:
        print("FAIL: uploaded name not found in `tgbak list` (output format differs? see below)\n" + listing[-600:])
        return 1
    rc, out, err = tg("restore", rn, "--stdout")
    if rc != 0 or out != payload:
        print(f"FAIL: restore rc={rc} {err[-200:]}")
        return 1
    print("PASS: upload, list and restore all work")
    return 0


def main():
    if (E("BACKUP_ENABLED", "1") or "1").lower() in ("0", "false", "no", "off"):
        print("backup: BACKUP_ENABLED=0 -> disabled", flush=True)
        status(state="disabled")
        return
    if not TOKEN:
        print("backup: TGBAK_TOKEN not set -> backup/restore is OFF (set TGBAK_TOKEN, then redeploy/restart)", flush=True)
        status(state="disabled", last_error="TGBAK_TOKEN not set")
        return
    os.makedirs(STATE, exist_ok=True)
    try:
        os.nice(5)
    except Exception:
        pass
    log(f"backup: name='{NAME}' server={st['remote']} every {INTERVAL}s paths={' '.join(PATHS)} compression={'zstd' if ZSTD else 'gzip'}")
    if not E("BACKUP_NAME") and not E("TAILSCALE_HOSTNAME") and NAME == _clean(socket.gethostname()):
        log("WARNING: no BACKUP_NAME / TAILSCALE_HOSTNAME / public URL to derive a stable name from; the container hostname may change on "
            "redeploy and the restore would not find the backup. Set BACKUP_NAME (unique per deployment).")
    marker = os.path.join(STATE, "restored")
    restored = os.path.exists(marker) and not E("BACKUP_FORCE_RESTORE")
    if restored:                                   # box kept its disk: local state is the truth, just continue
        try:
            HASHES.update(json.load(open(os.path.join(STATE, "hashes.json"))))
        except Exception:
            pass
        log("backup: state marker found, skipping restore")
    while True:
        try:
            if not ensure_client():
                status(state="error", last_error="tgbak client missing and could not be downloaded")
            else:
                if not restored:
                    restored = do_restore()
                    if not restored:
                        status(state="error", last_error="backup server not reachable, restore retried next cycle (backup is paused)")
                elif PENDING:
                    restore_pending(MANIFEST_UNITS)
                if restored:
                    backup_cycle()
        except Exception as e:
            log(f"cycle error (skipped): {e}")
            status(state="error", last_error=str(e)[:200])
        status(next=time.strftime("%F %T", time.localtime(time.time() + INTERVAL)))
        time.sleep(INTERVAL)


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    main()
