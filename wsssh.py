#!/usr/bin/env python3
"""SSH over the public URL (no Tailscale needed). Use it as an ssh ProxyCommand; needs only Python 3, no packages.

  curl -fsSL https://YOUR-URL/ssh-client -o ~/hermes-ssh.py
  export HERMES_TOKEN=<SSH_TOKEN of the server>
  ssh -o ProxyCommand="python3 ~/hermes-ssh.py https://YOUR-URL" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null root@hermes
  ssh ... root@hermes 'any command'          # for an assistant / script
  scp / rsync work too:  scp -o ProxyCommand="..." file root@hermes:/root/

Arguments: URL [TOKEN]   (token may also come from env HERMES_TOKEN; http:// and ws:// work for local tests)
"""
import os, sys, ssl, socket, struct, base64, select, threading
from urllib.parse import urlparse


def die(msg):
    sys.stderr.write(f"hermes-ssh: {msg}\n")
    sys.exit(1)


def mask(data, key):
    n = len(data)
    if not n:
        return data
    k = (key * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(k, "big")).to_bytes(n, "big")


def out(data):
    mv = memoryview(data)
    while len(mv):
        n = os.write(1, mv)
        mv = mv[n:]


def frame(opcode, payload):                       # client -> server frames must be masked
    n = len(payload)
    head = bytes([0x80 | opcode])
    if n < 126:
        head += bytes([0x80 | n])
    elif n < 65536:
        head += bytes([0x80 | 126]) + struct.pack(">H", n)
    else:
        head += bytes([0x80 | 127]) + struct.pack(">Q", n)
    key = os.urandom(4)
    return head + key + mask(payload, key)


def parse(buf):
    """-> (frames, rest). frame = (opcode, payload)"""
    out = []
    while True:
        if len(buf) < 2:
            break
        op, ln = buf[0] & 0x0F, buf[1] & 0x7F
        i = 2
        if ln == 126:
            if len(buf) < 4: break
            ln, i = struct.unpack(">H", buf[2:4])[0], 4
        elif ln == 127:
            if len(buf) < 10: break
            ln, i = struct.unpack(">Q", buf[2:10])[0], 10
        if buf[1] & 0x80:
            if len(buf) < i + 4 + ln: break
            key = bytes(buf[i:i + 4]); payload = mask(bytes(buf[i + 4:i + 4 + ln]), key); i += 4 + ln
        else:
            if len(buf) < i + ln: break
            payload = bytes(buf[i:i + ln]); i += ln
        out.append((op, payload))
        buf = buf[i:]
    return out, buf


def main():
    if len(sys.argv) < 2:
        die("usage: hermes-ssh.py URL [TOKEN]")
    u = urlparse(sys.argv[1] if "://" in sys.argv[1] else "https://" + sys.argv[1])
    token = sys.argv[2] if len(sys.argv) > 2 else os.environ.get("HERMES_TOKEN", "")
    if not token:
        die("no token: pass it as 2nd argument or set HERMES_TOKEN")
    tls = u.scheme in ("https", "wss")
    port = u.port or (443 if tls else 80)
    try:
        s = socket.create_connection((u.hostname, port), timeout=20)
        if tls:
            s = ssl.create_default_context().wrap_socket(s, server_hostname=u.hostname)
    except Exception as e:
        die(f"cannot connect to {u.hostname}:{port}: {e}")
    key = base64.b64encode(os.urandom(16)).decode()
    host = u.hostname + (f":{u.port}" if u.port else "")
    s.sendall((f"GET /ssh HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\nX-Ssh-Token: {token}\r\n"
               f"User-Agent: hermes-ssh\r\n\r\n").encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        d = s.recv(4096)
        if not d:
            die("server closed the connection during handshake")
        buf += d
    head, _, buf = buf.partition(b"\r\n\r\n")
    status = head.split(b"\r\n", 1)[0].decode("latin-1")
    if " 101 " not in status:
        die(f"server refused: {status} (wrong token? server asleep? sshd down?)")
    s.settimeout(None)
    lock = threading.Lock()

    def send(op, payload):
        with lock:
            s.sendall(frame(op, payload))

    def pump_stdin():
        try:
            while True:
                d = os.read(0, 16384)
                if not d:
                    break
                send(0x2, d)
        except Exception:
            pass
        try:
            send(0x8, b"")
        except Exception:
            pass
        try:
            s.shutdown(socket.SHUT_WR)
        except Exception:
            pass

    threading.Thread(target=pump_stdin, daemon=True).start()
    buf = bytearray(buf)
    try:
        while True:
            frames, rest = parse(bytes(buf))
            buf = bytearray(rest)
            for op, payload in frames:
                if op in (0x0, 0x1, 0x2):
                    out(payload)
                elif op == 0x8:
                    return
                elif op == 0x9:
                    send(0xA, payload)
            if frames:
                continue
            d = s.recv(65536)
            if not d:
                return
            buf += d
    except (OSError, BrokenPipeError):
        return


if __name__ == "__main__":
    main()
