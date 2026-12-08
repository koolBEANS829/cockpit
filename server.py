#!/usr/bin/env python3
"""Cockpit: local system dashboard. Stdlib + psutil (+ nvidia-smi or AMD sysfs for the GPU).

Runs on Linux, macOS and Windows. The built-in terminal needs a Unix pty (Linux/macOS).

Usage: python3 server.py [--host 127.0.0.1] [--port 8787]
"""
import argparse
import base64
import getpass
import hashlib
import hmac
import ipaddress
import platform
import re
import secrets
import json
import os
import select
import shutil
import signal
import socket
import struct
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import psutil

try:  # the terminal needs a Unix pty; without one (Windows) the dashboard runs without it
    import fcntl
    import pty
    import termios
    HAS_PTY = True
except ImportError:
    HAS_PTY = False

ROOT = Path(__file__).parent
TICK = 1.0          # stats interval (s)
PROC_EVERY = 2      # process table every N ticks
HISTORY = 120       # samples kept server-side so a fresh page has graphs

# ---------------------------------------------------------------- GPU reader
# One GPU is shown: an NVIDIA card through nvidia-smi (Linux and Windows), otherwise an AMD
# GPU through the Linux amdgpu driver's sysfs files. Anything else: the page hides the GPU.
GPU_FIELDS = ["name", "util", "mem_util", "mem_used", "mem_total", "temp",
              "power", "power_limit", "clk_gr", "clk_mem", "pstate"]
gpu_state = {}


def amd_gpu():
    """The first AMD GPU's sysfs device folder (Linux amdgpu driver), or None."""
    for card in sorted(Path("/sys/class/drm").glob("card*")):
        if re.fullmatch(r"card\d+", card.name) and (card / "device/gpu_busy_percent").exists():
            return card / "device"
    return None


def find_gpu():
    if shutil.which("nvidia-smi"):
        return "nvidia"
    if amd_gpu():
        return "amd"
    return None


GPU_KIND = find_gpu()   # "nvidia", "amd" or None


def nvidia_value(v):
    try:
        return float(v)
    except ValueError:
        return None if v.startswith("[") else v   # "[N/A]", "[Not Supported]" -> no reading


def nvidia_reader():
    q = ("name,utilization.gpu,utilization.memory,memory.used,memory.total,"
         "temperature.gpu,power.draw,power.limit,clocks.gr,clocks.mem,pstate")
    while True:
        try:
            p = subprocess.Popen(["nvidia-smi", "-i", "0", f"--query-gpu={q}",   # first GPU only
                                  "--format=csv,noheader,nounits", "-lms", "1000"],
                                 stdout=subprocess.PIPE, text=True)
            for line in p.stdout:
                vals = [v.strip() for v in line.split(",")]
                if len(vals) != len(GPU_FIELDS):
                    continue
                d = {k: nvidia_value(v) for k, v in zip(GPU_FIELDS, vals)}
                gpu_state.clear()
                gpu_state.update(d)
        except FileNotFoundError:
            return
        time.sleep(5)


def amd_reader(dev):
    def read(name, scale=1, base=dev):
        try:
            return int((base / name).read_text()) / scale
        except (OSError, ValueError):
            return None

    hwmon = next(iter(sorted(dev.glob("hwmon/hwmon*"))), None)
    try:
        name = (dev / "product_name").read_text().strip() or "AMD Radeon"
    except OSError:
        name = "AMD Radeon"      # integrated GPUs have no product_name
    while True:
        d = {"name": name, "util": read("gpu_busy_percent"),
             "mem_used": read("mem_info_vram_used", 2**20),   # MB, like nvidia-smi
             "mem_total": read("mem_info_vram_total", 2**20)}
        if hwmon:
            d["temp"] = read("temp1_input", 1000, hwmon)          # millidegrees
            d["power"] = read("power1_average", 1e6, hwmon)       # microwatts
            if d["power"] is None:
                d["power"] = read("power1_input", 1e6, hwmon)
            d["power_limit"] = read("power1_cap", 1e6, hwmon)
        gpu_state.clear()
        gpu_state.update(d)
        time.sleep(TICK)


def gpu_reader():
    if GPU_KIND == "nvidia":
        nvidia_reader()
    elif GPU_KIND == "amd":
        amd_reader(amd_gpu())


def gpu_procs():
    if GPU_KIND != "nvidia":
        return {}
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,used_memory",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=2).stdout
        return {int(a): float(b) for a, b in
                (l.split(",") for l in out.strip().splitlines() if "," in l)}
    except Exception:
        return {}


# ---------------------------------------------------------------- CPU temperature
# (sensor chip, label) pairs that mean "the whole CPU", best first. label None = any reading.
CPU_SENSORS = [
    ("coretemp", "Package id 0"),   # Intel
    ("coretemp", "Physical id 0"),  # Intel, older kernels
    ("k10temp", "Tdie"),            # AMD Ryzen: the real die temperature, when reported
    ("k10temp", "Tctl"),            # AMD Ryzen: control temperature (can carry an offset)
    ("zenpower", "Tdie"),           # AMD via the zenpower driver
    ("zenpower", "Tctl"),
    ("k8temp", None),               # old AMD
    ("cpu_thermal", None),          # Raspberry Pi and other ARM boards
    ("cpu-thermal", None),
    ("soc_thermal", None),
]


def find_cpu_temp(sensors):
    """CPU temperature from psutil.sensors_temperatures(), whatever the CPU make, or None."""
    def ok(s):
        return s.current and -40 < s.current < 150   # drop unwired probes
    for chip, label in CPU_SENSORS:
        for s in sensors.get(chip, []):
            if ok(s) and (label is None or s.label == label):
                return s.current
    for chip, readings in sensors.items():          # last resort: anything labelled as the CPU
        for s in readings:
            if ok(s) and re.search(r"\b(cpu|package)\b", f"{chip} {s.label}", re.I):
                return s.current
    return None


def os_name():
    system = platform.system()
    if system == "Darwin":
        return "macOS " + platform.mac_ver()[0]
    if system == "Windows":
        return f"Windows {platform.release()} ({platform.version()})"
    return f"{system} {platform.release()}"     # Linux: the kernel version, as before


# Mounts that are noise in a disk list: snap packages, container layers, RAM disks and
# macOS's own APFS system volumes (the user's files are on /System/Volumes/Data).
SKIP_FS = {"squashfs", "overlay", "tmpfs", "devtmpfs"}


def skip_mount(part):
    m = part.mountpoint
    return (part.fstype in SKIP_FS
            or m.startswith(("/snap/", "/var/snap/", "/var/lib/docker/"))
            or (m.startswith("/System/Volumes/") and m != "/System/Volumes/Data"))


# ---------------------------------------------------------------- sampler
class Sampler:
    def __init__(self):
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.latest = None
        self.history = []
        self.seq = 0
        self.prev_net = psutil.net_io_counters(pernic=True)
        self.prev_disk = psutil.disk_io_counters()
        self.prev_t = time.time()
        self.net_start = psutil.net_io_counters()
        self.started = time.time()
        self.procs = []
        psutil.cpu_percent(percpu=True)
        for p in psutil.process_iter():
            try:
                p.cpu_percent()
            except psutil.Error:
                pass

    def sample_procs(self):
        ncpu = psutil.cpu_count() or 1
        gp = gpu_procs()
        rows = []
        for p in psutil.process_iter(["pid", "name", "username", "memory_info",
                                      "status", "num_threads", "cmdline"]):
            try:
                try:
                    cpu = p.cpu_percent() / ncpu
                except psutil.AccessDenied:   # e.g. root's processes on macOS: list, no CPU %
                    cpu = None
                i = p.info
                rss = i["memory_info"].rss if i["memory_info"] else 0
                rows.append({
                    "pid": i["pid"], "name": i["name"] or "?",
                    "user": i["username"] or "", "cpu": None if cpu is None else round(cpu, 1),
                    "rss": rss, "thr": i["num_threads"] or 0,
                    "st": i["status"],
                    "cmd": " ".join(i["cmdline"] or [])[:160],
                    "gpu": gp.get(i["pid"]),
                })
            except psutil.Error:
                pass
        rows.sort(key=lambda r: (r["cpu"] or 0, r["rss"]), reverse=True)
        self.procs = rows[:60]
        self.proc_total = len(rows)

    def sample(self):
        now = time.time()
        dt = max(now - self.prev_t, 1e-3)
        self.prev_t = now

        net = psutil.net_io_counters(pernic=True)
        ifaces = {}
        rx = tx = 0.0
        for name, c in net.items():
            if name == "lo":
                continue
            p = self.prev_net.get(name)
            if not p:
                continue
            r = (c.bytes_recv - p.bytes_recv) / dt
            t = (c.bytes_sent - p.bytes_sent) / dt
            ifaces[name] = {"rx": r, "tx": t}
            rx += r
            tx += t
        self.prev_net = net
        tot = psutil.net_io_counters()

        d = psutil.disk_io_counters()
        dr = dw = 0.0
        if d and self.prev_disk:
            dr = (d.read_bytes - self.prev_disk.read_bytes) / dt
            dw = (d.write_bytes - self.prev_disk.write_bytes) / dt
        self.prev_disk = d

        temps = {}
        cpu_temp = None
        try:  # psutil has temperature sensors on Linux and FreeBSD only
            sensors = psutil.sensors_temperatures()
            cpu_temp = find_cpu_temp(sensors)
            for k, v in sensors.items():
                for s in v:
                    if s.current and -40 < s.current < 150:  # drop unwired probes
                        temps[f"{k}:{s.label or k}"] = s.current
        except Exception:
            pass

        vm = psutil.virtual_memory()
        sw = psutil.swap_memory()
        try:
            freq = psutil.cpu_freq()
        except Exception:   # not readable on some machines (e.g. some Macs)
            freq = None
        cores = psutil.cpu_percent(percpu=True)

        disks = []
        seen = set()
        for part in psutil.disk_partitions():
            if part.device in seen or skip_mount(part):   # same disk twice (btrfs subvolumes, bind mounts)
                continue
            seen.add(part.device)
            try:
                u = psutil.disk_usage(part.mountpoint)
                disks.append({"mnt": part.mountpoint, "dev": part.device,
                              "fs": part.fstype, "used": u.used,
                              "total": u.total, "pct": u.percent})
            except Exception:
                pass

        try:
            conns = psutil.net_connections("inet")
            est = sum(1 for c in conns if c.status == "ESTABLISHED")
            listen = sum(1 for c in conns if c.status == "LISTEN")
        except Exception:
            est = listen = None

        if self.seq % PROC_EVERY == 0:
            self.sample_procs()

        s = {
            "t": now,
            "cpu": sum(cores) / len(cores),
            "cores": cores,
            "freq": freq.current if freq and freq.current else None,
            "freq_max": freq.max if freq and freq.max else None,
            "load": psutil.getloadavg(),   # (os.getloadavg doesn't exist on Windows)
            "cpu_temp": cpu_temp,
            "temps": temps,
            "mem": {"used": vm.total - vm.available, "total": vm.total,
                    "cached": getattr(vm, "cached", 0) + getattr(vm, "buffers", 0),
                    "pct": vm.percent},
            "swap": {"used": sw.used, "total": sw.total, "pct": sw.percent},
            "net": {"rx": rx, "tx": tx, "ifaces": ifaces,
                    "sess_rx": tot.bytes_recv - self.net_start.bytes_recv,
                    "sess_tx": tot.bytes_sent - self.net_start.bytes_sent,
                    "boot_rx": tot.bytes_recv, "boot_tx": tot.bytes_sent,
                    "est": est, "listen": listen},
            "disk": {"r": dr, "w": dw, "parts": disks},
            "gpu": dict(gpu_state),
            "gpu_kind": GPU_KIND,
            "term": HAS_PTY,
            "procs": self.procs,
            "proc_total": getattr(self, "proc_total", 0),
            "uptime": now - psutil.boot_time(),
            "host": HOST,
            "kernel": OS_NAME,
        }
        with self.cond:
            self.seq += 1
            self.latest = s
            slim = {k: s[k] for k in ("t", "cpu", "cores", "cpu_temp")}
            slim["mem"] = s["mem"]["pct"]
            slim["net"] = {"rx": rx, "tx": tx}
            slim["disk"] = {"r": dr, "w": dw}
            slim["gpu"] = {k: s["gpu"].get(k) for k in ("util", "mem_used", "temp", "power")}
            self.history.append(slim)
            del self.history[:-HISTORY]
            self.cond.notify_all()

    def run(self):
        while True:
            t0 = time.time()
            try:
                self.sample()
            except Exception as e:  # keep the loop alive
                print("sample error:", e)
            time.sleep(max(0, TICK - (time.time() - t0)))


HOST = platform.node()
OS_NAME = os_name()
sampler = Sampler()


# ---------------------------------------------------------------- terminal
class Term:
    """One shared login shell on a pty. Output is broadcast to SSE clients."""

    def __init__(self):
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.buf = bytearray()   # scrollback replay for new clients
        self.chunks = []          # (seq, bytes)
        self.seq = 0
        self.fd = None
        self.pid = None

    def ensure(self):
        with self.lock:
            if self.pid:
                try:
                    os.waitpid(self.pid, os.WNOHANG)
                    os.kill(self.pid, 0)
                    return
                except (ChildProcessError, ProcessLookupError):
                    self.pid = None
            shell = os.environ.get("SHELL", "/bin/bash")
            pid, fd = pty.fork()
            if pid == 0:
                os.environ["TERM"] = "xterm-256color"
                os.chdir(os.path.expanduser("~"))
                os.execvp(shell, [shell, "-l"])
            self.pid, self.fd = pid, fd
            self.buf.clear()
            threading.Thread(target=self.pump, args=(fd,), daemon=True).start()

    def pump(self, fd):
        while True:
            try:
                r, _, _ = select.select([fd], [], [], 1)
                if not r:
                    continue
                data = os.read(fd, 65536)
            except OSError:
                data = b""
            if not data:
                with self.cond:
                    if self.fd == fd:
                        self.pid = None
                    msg = b"\r\n\x1b[2m[shell exited, press Enter to restart]\x1b[0m\r\n"
                    self.seq += 1
                    self.chunks.append((self.seq, msg))
                    self.cond.notify_all()
                return
            with self.cond:
                self.buf += data
                del self.buf[:-200_000]
                self.seq += 1
                self.chunks.append((self.seq, data))
                del self.chunks[:-500]
                self.cond.notify_all()

    def write(self, data: bytes):
        self.ensure()
        os.write(self.fd, data)

    def resize(self, cols, rows):
        if self.fd is not None:
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ,
                        struct.pack("HHHH", rows, cols, 0, 0))
            try:
                os.kill(self.pid, signal.SIGWINCH)
            except Exception:
                pass


# "dash" is the dashboard's terminal, "shell" the standalone /shell page.
terms = {"dash": Term(), "shell": Term()}


# ---------------------------------------------------------------- access
# Shell access rules:
#   localhost client + localhost Host header -> allowed, no password
#   Tailscale or home-LAN client + one of this machine's addresses as Host
#     + valid session -> allowed
#   anything else -> refused
AUTH_FILE = Path.home() / ".config/cockpit/auth.json"
SESSION_DAYS = 30
LOCAL_NAMES = {"127.0.0.1", "localhost", "[::1]"}
TS_NETS = [ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48")]
auth_lock = threading.Lock()
LOCKOUT_AFTER, LOCKOUT_SECS = 5, 300
lockout = {"fails": 0, "until": 0}
_ts_cache = {"t": 0, "names": set()}


def is_local(addr):
    return addr in ("127.0.0.1", "::1", "::ffff:127.0.0.1")


def is_tailscale(addr):
    try:
        ip = ipaddress.ip_address(addr.removeprefix("::ffff:"))
    except ValueError:
        return False
    return any(ip in n for n in TS_NETS)


def ts_names():
    """This machine's Tailscale IPs and MagicDNS names (cached 5 min)."""
    if time.time() - _ts_cache["t"] > 300:
        names = set()
        try:
            st = json.loads(subprocess.run(["tailscale", "status", "--json"], capture_output=True,
                                           text=True, timeout=3).stdout)["Self"]
            names.update(st.get("TailscaleIPs", []))
            names.update(f"[{ip}]" for ip in st.get("TailscaleIPs", []) if ":" in ip)
            dns = st.get("DNSName", "").rstrip(".")
            if dns:
                names.update({dns, dns.split(".")[0]})
        except Exception:
            pass
        _ts_cache.update(t=time.time(), names=names)
    return _ts_cache["names"]


def lan_nets():
    """Private IPv4 subnets this machine sits on directly (home Wi-Fi / Ethernet)."""
    nets = []
    for name, addrs in psutil.net_if_addrs().items():
        if name == "lo" or name.startswith("tailscale"):
            continue
        for a in addrs:
            if a.family == socket.AF_INET and a.netmask:
                n = ipaddress.ip_network(f"{a.address}/{a.netmask}", strict=False)
                if n.is_private:
                    nets.append((ipaddress.ip_address(a.address), n))
    return nets


def is_lan(addr):
    try:
        ip = ipaddress.ip_address(addr.removeprefix("::ffff:"))
    except ValueError:
        return False
    return any(ip in n for _, n in lan_nets())


def own_names():
    return ts_names() | {str(ip) for ip, _ in lan_nets()}


def host_only(h):
    return h.rsplit(":", 1)[0] if not h.endswith("]") else h


def local_host_header(h):
    # Blocks DNS-rebinding: a foreign site resolving to 127.0.0.1 still sends its own Host.
    return host_only(h) in LOCAL_NAMES


def load_auth():
    try:
        return json.loads(AUTH_FILE.read_text())
    except Exception:
        return {}


def save_auth(a):
    AUTH_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = AUTH_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(a))
    tmp.chmod(0o600)
    tmp.replace(AUTH_FILE)


def hash_pw(pw, salt):
    return hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1).hex()


def set_password(pw):
    salt = secrets.token_hex(16)
    save_auth({"salt": salt, "hash": hash_pw(pw, salt), "sessions": {}})  # logs everyone out


def check_password(pw):
    a = load_auth()
    if not a.get("hash"):
        return False
    return hmac.compare_digest(hash_pw(pw, a["salt"]), a["hash"])


def new_session():
    with auth_lock:
        a = load_auth()
        tok = secrets.token_urlsafe(32)
        now = time.time()
        a["sessions"] = {k: v for k, v in a.get("sessions", {}).items() if v > now}
        a["sessions"][hashlib.sha256(tok.encode()).hexdigest()] = now + SESSION_DAYS * 86400
        save_auth(a)
    return tok


def session_valid(tok):
    if not tok:
        return False
    exp = load_auth().get("sessions", {}).get(hashlib.sha256(tok.encode()).hexdigest())
    return bool(exp and exp > time.time())


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def send_body(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def sse_start(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

    def sse(self, event, data):
        self.wfile.write(f"event: {event}\ndata: {data}\n\n".encode())
        self.wfile.flush()

    # -- access helpers
    def cookie(self, name):
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return None

    def via_local(self):
        return is_local(self.client_address[0]) and local_host_header(self.headers.get("Host", ""))

    def via_remote(self):
        addr = self.client_address[0]
        return ((is_tailscale(addr) or is_lan(addr))
                and host_only(self.headers.get("Host", "")) in own_names())

    def shell_access(self):
        """None if allowed, else (code, message)."""
        if not HAS_PTY:
            return 501, b"the shell needs Linux or macOS; this system has no pty"
        if self.via_local():
            return None
        if not self.via_remote():
            return 403, b"shell is only reachable from home Wi-Fi or Tailscale"
        if not session_valid(self.cookie("cockpit_session")):
            return 401, b"login required"
        return None

    def term_id(self):
        q = self.path.partition("?")[2]
        sid = dict(p.partition("=")[::2] for p in q.split("&") if p).get("s", "dash")
        return sid if sid in terms else None

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            self.send_body(200, (ROOT / "index.html").read_bytes(),
                           "text/html; charset=utf-8")
        elif path == "/shell":
            self.send_body(200, (ROOT / "shell.html").read_bytes(),
                           "text/html; charset=utf-8")
        elif path == "/stats":
            self.stream_stats()
        elif path == "/auth":
            err = self.shell_access()
            if err:
                return self.send_body(err[0], err[1], "text/plain")
            self.send_body(200, b"ok", "text/plain")
        elif path == "/term":
            err = self.shell_access()
            if err:
                return self.send_body(err[0], err[1], "text/plain")
            t = self.term_id()
            if not t:
                return self.send_body(404, b"no such terminal", "text/plain")
            self.stream_term(terms[t])
        else:
            self.send_body(404, b"not found", "text/plain")

    def stream_stats(self):
        self.sse_start()
        try:
            with sampler.cond:
                hist = list(sampler.history)
                seq = sampler.seq
            self.sse("history", json.dumps(hist))
            while True:
                with sampler.cond:
                    sampler.cond.wait_for(lambda: sampler.seq != seq, timeout=15)
                    if sampler.seq == seq:
                        s = None
                    else:
                        seq, s = sampler.seq, sampler.latest
                if s is None:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                else:
                    self.sse("stats", json.dumps(s))
        except (BrokenPipeError, ConnectionResetError):
            pass

    def stream_term(self, term):
        term.ensure()
        self.sse_start()
        try:
            with term.cond:
                replay = bytes(term.buf)
                seq = term.seq
            self.sse("out", base64.b64encode(replay).decode())
            while True:
                with term.cond:
                    term.cond.wait_for(lambda: term.seq != seq, timeout=15)
                    new = [c for s, c in term.chunks if s > seq]
                    seq = term.seq
                if new:
                    self.sse("out", base64.b64encode(b"".join(new)).decode())
                else:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(min(n, 1 << 20))
        # Reject cross-site requests (another site POSTing keystrokes to us).
        origin = self.headers.get("Origin")
        host = self.headers.get("Host", "")
        if origin and origin.split("://", 1)[-1] != host:
            return self.send_body(403, b"bad origin", "text/plain")
        path = self.path.split("?")[0]

        if path == "/login":
            if not self.via_remote():
                return self.send_body(403, b"login is only available from home Wi-Fi or Tailscale", "text/plain")
            with auth_lock:  # serialises guesses; each failure costs 2 s
                if time.time() < lockout["until"]:
                    wait = int(lockout["until"] - time.time()) + 1
                    return self.send_body(429, f"too many wrong passwords, try again in {wait}s".encode(), "text/plain")
                try:
                    ok = check_password(json.loads(body).get("password", ""))
                except Exception:
                    ok = False
                if not ok:
                    time.sleep(2)
                    lockout["fails"] += 1
                    if lockout["fails"] >= LOCKOUT_AFTER:
                        lockout.update(fails=0, until=time.time() + LOCKOUT_SECS)
                        print(f"login locked for {LOCKOUT_SECS}s after {LOCKOUT_AFTER} failures"
                              f" (last from {self.client_address[0]})", flush=True)
                    return self.send_body(401, b"wrong password", "text/plain")
                lockout["fails"] = 0
            tok = new_session()
            self.send_response(204)
            self.send_header("Set-Cookie", f"cockpit_session={tok}; Path=/; HttpOnly; "
                             f"SameSite=Strict; Max-Age={SESSION_DAYS * 86400}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if path in ("/term/in", "/term/resize"):
            err = self.shell_access()
            if err:
                return self.send_body(err[0], err[1], "text/plain")
            t = self.term_id()
            if not t:
                return self.send_body(404, b"no such terminal", "text/plain")
            term = terms[t]
            if path == "/term/in":
                term.write(body)
            else:
                d = json.loads(body)
                term.resize(int(d["cols"]), int(d["rows"]))
            return self.send_body(204, b"", "text/plain")

        if not self.via_local():
            return self.send_body(403, b"localhost only", "text/plain")
        if path == "/kill":
            d = json.loads(body)
            try:
                p = psutil.Process(int(d["pid"]))
                p.kill() if d.get("force") else p.terminate()   # SIGKILL / SIGTERM; on Windows both end it
            except psutil.Error as e:
                return self.send_body(400, str(e).encode(), "text/plain")
        else:
            return self.send_body(404, b"not found", "text/plain")
        self.send_body(204, b"", "text/plain")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--set-password", action="store_true",
                    help="set the /shell password (prompts), then exit")
    a = ap.parse_args()
    if a.set_password:
        pw = getpass.getpass("New shell password: ")
        if len(pw) < 8 or pw != getpass.getpass("Again: "):
            raise SystemExit("not set: passwords differ or shorter than 8 chars")
        set_password(pw)
        raise SystemExit(f"saved to {AUTH_FILE}; existing sessions logged out")
    threading.Thread(target=gpu_reader, daemon=True).start()
    threading.Thread(target=sampler.run, daemon=True).start()
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    srv.daemon_threads = True
    print(f"cockpit on http://{a.host}:{a.port}  (GPU: {GPU_KIND or 'none found'};"
          f" shell: {'on' if HAS_PTY else 'off, no pty on this system'})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
