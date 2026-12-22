#!/usr/bin/env python3
"""ipkvmctl: drive a KVM over IP from the command line. Supported: kvmd-based KVMs, tested on GL.iNet's Comet
(GL-RM1 / GL-RM1PE, which run GL.iNet's fork of PiKVM's kvmd).

usage: ipkvmctl COMMAND TARGET [ARGS...]      ipkvmctl jobs      ipkvmctl COMMAND --help

TARGET is a KVM (its host name or address) or a machine named in the optional inventory, which says which KVM the
machine is on (`kvm:`). A name without a dot gets the IPKVMCTL_DOMAIN suffix (none by default). Settings come from the
environment or ~/.config/ipkvmctl/config: IPKVMCTL_PASSWORD, IPKVMCTL_DOMAIN, IPKVMCTL_INVENTORY (see the README).

Commands (each takes TARGET first, except jobs):
  info                       firmware, kvmd, HID, video signal, virtual media, USB gadget at a glance
  check                      probe every API route and the ssh side this tool uses (run after a firmware update)
  shot [OUT]                 screenshot (PNG/JPEG by extension), waking a sleeping display with Shift
  key COMBO...               press keys: KeyboardEvent.code names, + joins a chord (ControlLeft+AltLeft+F2)
  type TEXT | -              type US-layout ASCII (\\n \\t \\\\ escapes; - reads stdin as is)
  mouse move|click|scroll    absolute mouse in capture pixels (or N%), buttons, wheel
  boot-menu                  tap (or hold) the machine's inventory boot_menu key through its firmware's window
  rec SECONDS OUT.h264       record the raw H.264 stream, reconnecting across signal drops
  wait signal|nosignal       wait for the HDMI signal to come or go (keeps the streamer running itself)
  msd [ls|upload|attach|detach|rm]   virtual media: images, fast upload, attach as CD or as a USB disk
  usb [state|order]          the target side of the USB gadget: UDC state, function order, LUN files
  ssh [CMD...]               root shell on the KVM (the password is IPKVMCTL_PASSWORD, or asked for)
  jobs                       ipkvmctl jobs running on this computer, per KVM

Video runs only while a client holds kvmd's websocket; every command that needs it holds its own and answers
kvmd's pings, so it is not dropped after 10-15 s.
"""
import argparse, base64, contextlib, dataclasses, hashlib, http.client, json, os, random, re, shlex, signal, socket
import getpass, ssl, subprocess, sys, tempfile, threading, time, urllib.error, urllib.parse, urllib.request

__version__ = "0.1.0"

CONFIG_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "ipkvmctl")


def read_config(path):
    """KEY=value lines (# comments, optional quotes); the environment wins over the file."""
    conf = {}
    if os.path.exists(path):
        with open(path) as f:
            for line in f:
                key, sep, val = line.strip().partition("=")
                if sep and not key.startswith("#"):
                    conf[key.strip().removeprefix("export ").strip()] = val.strip().strip("'\"")
    return conf


def setting(conf, key, default=""):
    return os.environ.get(key) or conf.get(key) or default


CONFIG = os.environ.get("IPKVMCTL_CONFIG") or os.path.join(CONFIG_DIR, "config")
_conf = read_config(CONFIG)
PASSWORD = setting(_conf, "IPKVMCTL_PASSWORD")
DOMAIN = setting(_conf, "IPKVMCTL_DOMAIN")
if DOMAIN and not DOMAIN.startswith("."):
    DOMAIN = "." + DOMAIN
INVENTORY = os.path.expanduser(setting(_conf, "IPKVMCTL_INVENTORY", os.path.join(CONFIG_DIR, "inventory.yaml")))
MEDIA = "/userdata/media"
GADGET = "/sys/kernel/config/usb_gadget/rockchip"
CTX = ssl._create_unverified_context()  # self-signed certificate on every Comet


class Fail(Exception):
    def __init__(self, msg, code=None):
        super().__init__(msg)
        self.code = code  # the HTTP status, for kvmd's answers


class Dropped(Fail):
    """The KVM lost a command's output; the command itself ran (Ssh.run)."""


def password():
    """The KVM's admin/root password: IPKVMCTL_PASSWORD, else asked for once on a terminal."""
    global PASSWORD
    if not PASSWORD:
        if not sys.stdin.isatty():
            raise Fail(f"no password: set IPKVMCTL_PASSWORD, in the environment or in {CONFIG}")
        PASSWORD = getpass.getpass("KVM password (admin/root): ")
    return PASSWORD


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


def poll(fn, secs, every=0.5):
    """fn()'s first truthy result, asking until secs have passed (at least once); None if it never is."""
    end = time.monotonic() + secs
    while True:
        r = fn()
        if r or time.monotonic() >= end:
            return r or None
        time.sleep(every)


# ---------------------------------------------------------------------------------------------------------- targets

def read_inventory(path=INVENTORY):
    """{name: {field: value}} for every host in the inventory (machines and KVMs alike). PyYAML when present,
    otherwise a small reader that is enough for the inventory's flat `name:` / `  field: value` layout."""
    if not os.path.exists(path):
        return {}
    try:
        import yaml
    except ImportError:
        return read_inventory_flat(path)
    hosts = {}

    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "hosts" and isinstance(v, dict):
                    hosts.update({str(h): f if isinstance(f, dict) else {} for h, f in v.items()})
                else:
                    walk(v)
    with open(path) as f:
        walk(yaml.load(f, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader)))
    return hosts


def read_inventory_flat(path):
    hosts, stack = {}, []  # stack of (indent, key) down to the current line
    with open(path) as f:
        for line in f:
            body = line.split(" #", 1)[0].rstrip()
            if not body.strip() or body.lstrip().startswith("#"):
                continue
            ind = len(body) - len(body.lstrip())
            while stack and stack[-1][0] >= ind:
                stack.pop()
            m = re.fullmatch(r"\s*([A-Za-z0-9_.-]+):\s*(.*)", body)
            if not m:
                continue
            key, val = m.groups()
            parents = [k for _, k in stack]
            if parents[-1:] == ["hosts"]:  # a host
                hosts.setdefault(key, {})
            elif parents[-2:-1] == ["hosts"]:  # one of its fields; an empty value is null, as in YAML
                v = val.strip().strip("'\"")
                hosts[parents[-1]][key] = None if v in ("", "null", "~") else v
            if val == "":
                stack.append((ind, key))
    return hosts


@dataclasses.dataclass
class Target:
    name: str
    host: str
    machine: str = None
    inv: dict = dataclasses.field(default_factory=dict)  # the machine's inventory fields

    def __str__(self):
        return f"{self.name} ({self.machine})" if self.machine else self.name


def resolve(arg, inventory=None):
    """TARGET -> Target. A KVM by host name or address, or a machine by the inventory's `kvm:` field."""
    inv = read_inventory() if inventory is None else inventory
    machine = None
    if ":" in arg:
        raise Fail(f"{arg}: no ports or IPv6 addresses (port switching on a multi-port KVM is not supported yet)")
    if re.fullmatch(r"[\d.]+", arg):
        name = host = arg
    elif "." in arg:
        name, host = arg.split(".")[0], arg
    elif arg in inv and "kvm" in inv[arg]:
        machine, kvm = arg, inv[arg]["kvm"]
        if not kvm:
            raise Fail(f"{arg} has no KVM (inventory: kvm: null)")
        name, _, port = str(kvm).partition(":")
        if port:
            raise Fail(f"{arg} is on port {port} of the multi-port {name}: port switching is not supported yet")
        host = name + DOMAIN
    elif re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", arg):  # a KVM's own host name
        name, host = arg, arg + DOMAIN
    else:
        raise Fail(f"bad target {arg!r}: a KVM's host name or address, or a machine in {INVENTORY}")
    info = inv.get(name, {})
    tool = info.get("tool")
    if tool and tool not in ("ipkvmctl", "kvmd"):
        raise Fail(f"{name} is a {info.get('model', 'KVM ipkvmctl does not drive')}: use {tool}; ipkvmctl drives "
                   "kvmd-based KVMs (GL.iNet Comet)")
    if machine is None:  # which machine is on this KVM, for messages; none when a multi-port KVM has several
        on_kvm = [h for h, f in inv.items() if str(f.get("kvm") or "").split(":")[0] == name]
        machine = on_kvm[0] if len(on_kvm) == 1 else None
    return Target(name, host, machine, inv.get(machine, {}) if machine else {})


# -------------------------------------------------------------------------------------------------------- kvmd API

def kvmd_error(body, default):
    """The message in kvmd's {"ok": false, "result": {"error", "error_msg"}} answer."""
    try:
        res = json.loads(body).get("result") or {}
        return res.get("error_msg") or res.get("error") or default
    except (ValueError, AttributeError):
        return default


class Api:
    def __init__(self, target):
        self.t, self.token, self.error = target, None, None

    def headers(self):
        return {"Cookie": f"auth_token={self.token}"} if self.token else {}

    def _open(self, method, path, params=None, body=None, timeout=15, login=True):
        """urlopen, logging in on the first 401/403 (kvmd's auth on); every failure as Fail, with the HTTP status."""
        url = f"https://{self.t.host}{path}" + ("?" + urllib.parse.urlencode(params) if params else "")
        while True:
            req = urllib.request.Request(url, data=body, method=method, headers=self.headers())
            try:
                return urllib.request.urlopen(req, context=CTX, timeout=timeout)
            except urllib.error.HTTPError as e:
                if e.code in (401, 403) and login:
                    self.login()
                    login = False
                    continue
                raise Fail(f"{self.t.name}: {method} {path}: HTTP {e.code}: {kvmd_error(e.read(), e.reason)}",
                           e.code) from None
            except (urllib.error.URLError, OSError) as e:
                raise Fail(f"{self.t.name}: {method} {path}: {getattr(e, 'reason', e)}") from None

    def login(self):
        """Stock kvmd hands the token over as the auth_token cookie; take a token in the result too."""
        body = urllib.parse.urlencode({"user": "admin", "passwd": password()}).encode()
        try:
            with self._open("POST", "/api/auth/login", body=body, login=False) as r:
                cookies = r.headers.get_all("Set-Cookie") or []
                result = json.load(r).get("result") or {}
        except Fail as e:
            raise Fail(f"{e} (logging in as admin with IPKVMCTL_PASSWORD)") from None
        except ValueError:
            result = {}
        m = next((m for c in cookies if (m := re.match(r"auth_token=([^;]+)", c))), None)
        self.token = m.group(1) if m else result.get("token") or ""

    def call(self, method, path, params=None, body=None):
        """kvmd's {"ok", "result"} envelope -> result."""
        with self._open(method, "/api/" + path, params, body) as r:
            try:
                return json.load(r).get("result")
            except ValueError:
                raise Fail(f"{self.t.name}: {method} /api/{path}: not JSON") from None

    def get(self, path, **params):
        return self.call("GET", path, params or None)

    def post(self, path, **params):
        return self.call("POST", path, params or None, body=b"")

    def stream(self):
        """The raw H.264 stream (only flowing while a websocket client is connected)."""
        return self._open("GET", "/streamer/stream", timeout=5)

    def source(self):
        """The streamer's source block plus `signal`; None while no streamer runs (no client, or it is restarting)
        or kvmd can't be asked (the reason is kept in self.error)."""
        try:
            st = (self.get("streamer") or {}).get("streamer") or {}
        except Fail as e:
            self.error = e
            return None
        src = st.get("source")
        if src is None:
            return None
        # source.online stays true with no HDMI input at all: hdmi.signal (when the firmware has it) and
        # real_resolution tell
        rr, hdmi = src.get("real_resolution"), (st.get("hdmi") or {}).get("signal")
        return dict(src, signal=rr not in (None, "", "no_signal") if hdmi is None else bool(hdmi) and rr != "no_signal")


def wait_fps(api, secs):
    """The source once it captures frames, None after secs: captured_fps reads 0 for a moment after the streamer
    starts, and stays 0 while the display sleeps."""
    def lit():
        src = api.source()
        return src if src and src.get("captured_fps") else None
    return poll(lit, secs)


class WS:
    """kvmd's /api/ws: keys and mouse go out as binary frames; a reader thread answers pings so kvmd keeps the
    session (and with it the video streamer) alive for as long as this object is open."""

    def __init__(self, api, stream=True):
        self.api, self.stream, self.lock, self.outage = api, stream, threading.Lock(), False
        self._connect()

    def _connect(self):
        api, host, logged_in, err = self.api, self.api.t.host, False, None
        for _ in range(4):
            try:
                s = CTX.wrap_socket(socket.create_connection((host, 443), timeout=10), server_hostname=host)
                cookie = "".join(f"{k}: {v}\r\n" for k, v in api.headers().items())
                s.sendall((f"GET /api/ws?stream={int(self.stream)} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {base64.b64encode(os.urandom(16)).decode()}"
                           f"\r\nSec-WebSocket-Version: 13\r\n{cookie}\r\n").encode())
                buf = b""
                while b"\r\n\r\n" not in buf:
                    d = s.recv(4096)
                    if not d:
                        raise ConnectionResetError("closed during the handshake")
                    buf += d
            except (ssl.SSLError, ConnectionResetError) as e:  # kvmd's nginx now and then answers a handshake
                err = e  # with garbage (WRONG_VERSION_NUMBER)
                time.sleep(1)
                continue
            except OSError as e:
                raise Fail(f"{api.t.name}: websocket: {e}") from None
            status = buf.split(b"\r\n")[0].decode(errors="replace")
            if " 101 " in status:
                break
            s.close()
            if (" 401 " in status or " 403 " in status) and not logged_in:
                api.login()
                logged_in = True
                continue
            raise Fail(f"{api.t.name}: websocket refused: {status}")
        else:
            raise Fail(f"{api.t.name}: websocket: {err}")
        self.rest, self.s = buf.split(b"\r\n\r\n", 1)[1], s
        s.settimeout(60)  # kvmd pings every few seconds: a silent minute means the KVM or the path is gone
        self.alive = True
        threading.Thread(target=self._reader, daemon=True).start()

    def ensure(self):
        """Reconnect when kvmd dropped us; False (logged once per outage, after a second's wait) while that fails."""
        if self.alive:
            return True
        with contextlib.suppress(OSError):
            self.s.close()
        try:
            self._connect()
        except Fail as e:
            if not self.outage:
                log(f"websocket lost, retrying: {e}")
            self.outage = True
            time.sleep(1)
            return False
        if self.outage:
            log("websocket back")
        self.outage = False
        return True

    def _recv(self, n):
        while len(self.rest) < n:
            d = self.s.recv(65536)
            if not d:
                raise ConnectionResetError("websocket closed")
            self.rest += d
        out, self.rest = self.rest[:n], self.rest[n:]
        return out

    def _reader(self):
        try:
            while True:
                b0, b1 = self._recv(2)
                op, n = b0 & 0x0F, b1 & 0x7F
                if n == 126:
                    n = int.from_bytes(self._recv(2), "big")
                elif n == 127:
                    n = int.from_bytes(self._recv(8), "big")
                payload = self._recv(n)
                if op == 0x9:
                    self.send(payload, op=0xA)
                elif op == 0x8:
                    break
        except (OSError, ValueError, Fail):
            pass
        self.alive = False

    def send(self, payload, op=2):
        if not self.alive:
            raise Fail(f"{self.api.t.name}: kvmd closed the websocket")
        with self.lock:
            self.s.sendall(frame(payload, op))

    def key(self, code, state):
        self.send(bytes([1, 1 if state else 0]) + code.encode())

    def press(self, combo, hold=0.05):
        for k in combo:
            self.key(k, True)
            time.sleep(0.02)
        time.sleep(hold)
        for k in reversed(combo):
            self.key(k, False)
            time.sleep(0.02)
        time.sleep(0.05)

    def hold(self, combos, secs):
        """Keep the keys down for secs, re-sending the press every 0.2 s so it survives the USB re-enumeration in a
        boot (a Mac's picker: AltLeft through the chime)."""
        keys = [k for c in combos for k in c]
        end = time.monotonic() + secs
        while True:
            for k in keys:
                self.key(k, True)
            if time.monotonic() >= end:
                break
            time.sleep(0.2)
        for k in reversed(keys):
            self.key(k, False)

    def tap(self, combos, secs, every, press):
        """Press the combos over and over for secs; how many rounds."""
        end, n = time.monotonic() + secs, 0
        while time.monotonic() < end:
            for c in combos:
                self.press(c, press)
            n += 1
            time.sleep(every)
        return n

    def mouse_abs(self, x, y):  # kvmd's range is -32768..32767 on both axes
        self.send(bytes([3]) + x.to_bytes(2, "big", signed=True) + y.to_bytes(2, "big", signed=True))

    def mouse_button(self, button, state):
        self.send(bytes([2, 1 if state else 0]) + button.encode())

    def close(self):
        with contextlib.suppress(OSError, Fail):
            if self.alive:
                self.send(b"", op=0x8)
        with contextlib.suppress(OSError):
            self.s.close()
        self.alive = False

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def input_ws(api, stream=False):
    ws = WS(api, stream)
    time.sleep(0.3)  # settle after the handshake before the first event, as the older scripts did
    return ws


def frame(payload, op=2):
    """One masked client-to-server websocket frame."""
    mk = os.urandom(4)
    n = len(payload)
    if n < 126:
        hdr = bytes([0x80 | op, 0x80 | n])
    elif n < 65536:
        hdr = bytes([0x80 | op, 0x80 | 126]) + n.to_bytes(2, "big")
    else:
        hdr = bytes([0x80 | op, 0x80 | 127]) + n.to_bytes(8, "big")
    return hdr + mk + bytes(c ^ mk[i % 4] for i, c in enumerate(payload))


# ------------------------------------------------------------------------------------------------------------ ssh

class Ssh:
    """root on the KVM: Dropbear, password only. The host key is checked under the KVM's own name (HostKeyAlias),
    so the key stays valid when the KVM's address changes, and strictly, so a missing key fails at once instead of the
    askpass helper answering the host-key prompt with the password and hanging."""

    BEGIN, END = "__ipkvmctl_begin__", "__ipkvmctl_end__="

    def __init__(self, target):
        self.t = target
        self.tmp = tempfile.TemporaryDirectory(prefix="ipkvmctl-")
        askpass = os.path.join(self.tmp.name, "askpass")
        with open(askpass, "w") as f:
            f.write('#!/bin/sh\nprintf "%s\\n" "$IPKVMCTL_ASKPASS_PASSWORD"\n')
        os.chmod(askpass, 0o700)
        self.env = dict(os.environ, SSH_ASKPASS=askpass, SSH_ASKPASS_REQUIRE="force", DISPLAY=":0",
                        IPKVMCTL_ASKPASS_PASSWORD=password())

    def argv(self, *cmd, tty=False):
        return ["ssh", "-o", "PubkeyAuthentication=no", "-o", "PreferredAuthentications=password,keyboard-interactive",
                "-o", f"HostKeyAlias={self.t.name}", "-o", "StrictHostKeyChecking=yes", "-o", "LogLevel=error",
                "-o", "ConnectTimeout=10", *(["-t"] if tty else []), f"root@{self.t.host}", *cmd]

    def run(self, script, check=True, timeout=120, retry=True):
        """Run a shell script as root; its stdout. The Comet's Dropbear drops a new session's output for about a
        second after kvmd stops its streamer (the last websocket client leaving, ours or another session's), while
        the commands still run. Markers around the output catch that: an idempotent script (retry=True) is run
        again, anything else raises Dropped instead of returning a silently truncated answer."""
        wrapped = f"echo {self.BEGIN}\n{script}\necho {self.END}$?"
        for _ in range(4):
            try:
                r = subprocess.run(self.argv(wrapped), env=self.env, capture_output=True, timeout=timeout, text=True,
                                   stdin=subprocess.DEVNULL)
            except subprocess.TimeoutExpired:
                raise Fail(f"{self.t.name}: ssh: no answer within {timeout} s") from None
            err = r.stderr.strip()
            if r.returncode == 255:  # ssh's own failure: connection, authentication, host key
                if "Host key verification failed" in err:
                    err += (f"\n  no host key for {self.t.name} in known_hosts: add it with\n  ssh-keyscan "
                            f"{self.t.host} 2>/dev/null | grep -v '^#' | sed 's/^[^ ]*/{self.t.name}/' >> "
                            f"~/.ssh/known_hosts")
                raise Fail(f"{self.t.name}: ssh: {err or 'exit 255'}")
            out = r.stdout
            if out.startswith(self.BEGIN + "\n"):
                body, sep, rc = out[len(self.BEGIN) + 1:].rpartition(self.END)
                if not sep:  # the script itself stopped (set -e, exit)
                    body, rc = out[len(self.BEGIN) + 1:], str(r.returncode)
                if check and rc.strip() != "0":
                    raise Fail(f"{self.t.name}: ssh: exit {rc.strip()}: {err or body.strip()[-500:]}")
                return body
            if not retry:
                raise Dropped(f"{self.t.name}: ssh: the KVM dropped the command's output (it ran; check its effect)")
            time.sleep(1.5)
        raise Fail(f"{self.t.name}: ssh: no complete output after 4 tries")

    def close(self):
        self.tmp.cleanup()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


# ----------------------------------------------------------------------------------------------------------- jobs
# Commands register here so a second session sees them before driving the same KVM (two jobs racing for one boot
# both fail, and waste the person's power cycle). /run/user/UID even when XDG_RUNTIME_DIR is unset (cron, ssh), so
# every session of the user on this computer shares it.

_RUN = f"/run/user/{os.getuid()}"
JOBS = os.path.join(os.environ.get("XDG_RUNTIME_DIR")
                    or (_RUN if os.path.isdir(_RUN) else f"/tmp/ipkvmctl-{os.getuid()}"),
                    "ipkvmctl")


def jobs_live(kvm=None):
    out = []
    if not os.path.isdir(JOBS):
        return out
    for fn in sorted(os.listdir(JOBS)):
        if not fn.endswith(".json"):
            continue
        p = os.path.join(JOBS, fn)
        try:
            with open(p) as f:
                j = json.load(f)
            os.kill(j["pid"], 0)
        except (OSError, ValueError, KeyError):
            with contextlib.suppress(OSError):
                os.unlink(p)
            continue
        if j["pid"] != os.getpid() and (kvm is None or j["kvm"] == kvm):
            out.append(j)
    return out


class Job:
    """What a command does about other ipkvmctl jobs on its KVM (the parser's job= per command): None nothing; "note"
    lists them; "job" also registers this one for others to see; "input" also refuses to start while another job
    sends input, unless forced."""

    def __init__(self, target, what, kind, force=False):
        self.path = None
        if not kind:
            return
        others = jobs_live(target.name)
        lines = "\n".join(f"  pid {j['pid']} since {j['since']}: {j['what']}" for j in others)
        if kind == "input" and not force and any(j.get("input") for j in others):
            raise Fail(f"{target.name} already has a job sending input:\n{lines}\n(--force to run anyway)")
        if others:
            log(f"note: other ipkvmctl jobs on {target.name}:\n{lines}")
        if kind == "note":
            return
        os.makedirs(JOBS, exist_ok=True)
        self.path = os.path.join(JOBS, f"{target.name}.{os.getpid()}.json")
        with open(self.path + ".tmp", "w") as f:  # written aside and renamed: a reader never sees half a file
            json.dump({"pid": os.getpid(), "kvm": target.name, "what": what, "input": kind == "input",
                       "since": time.strftime("%F %T")}, f)
        os.replace(self.path + ".tmp", self.path)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        if self.path:
            with contextlib.suppress(OSError):
                os.unlink(self.path)


# ----------------------------------------------------------------------------------------------------------- keys

CHARS = {"\n": "Enter", "\t": "Tab", " ": "Space", ".": "Period", "-": "Minus", "/": "Slash", ",": "Comma",
         ";": "Semicolon", "'": "Quote", "=": "Equal", "[": "BracketLeft", "]": "BracketRight", "\\": "Backslash",
         "`": "Backquote"}
# The rest of US ASCII is Shift plus a key: right only on a target with a US layout (the default
# of most installers and live ISOs).
SHIFTED = {":": "Semicolon", "|": "Backslash", "_": "Minus", "\"": "Quote", "<": "Comma", ">": "Period",
           "?": "Slash", "+": "Equal", "{": "BracketLeft", "}": "BracketRight", "~": "Backquote", "!": "Digit1",
           "@": "Digit2", "#": "Digit3", "$": "Digit4", "%": "Digit5", "^": "Digit6", "&": "Digit7", "*": "Digit8",
           "(": "Digit9", ")": "Digit0"}
KEY_ALIASES = {"esc": "Escape", "enter": "Enter", "return": "Enter", "tab": "Tab", "space": "Space",
               "backspace": "Backspace", "del": "Delete", "delete": "Delete", "up": "ArrowUp", "down": "ArrowDown",
               "left": "ArrowLeft", "right": "ArrowRight", "ctrl": "ControlLeft", "alt": "AltLeft",
               "shift": "ShiftLeft", "super": "MetaLeft", "meta": "MetaLeft", "win": "MetaLeft", "cmd": "MetaLeft",
               "option": "AltLeft", "pgup": "PageUp", "pgdn": "PageDown", "home": "Home", "end": "End"}


def char_keys(c):
    if c.isascii() and c.isalpha():
        return (["ShiftLeft"] if c.isupper() else []) + ["Key" + c.upper()]
    if c.isascii() and c.isdigit():
        return ["Digit" + c]
    if c in CHARS:
        return [CHARS[c]]
    if c in SHIFTED:
        return ["ShiftLeft", SHIFTED[c]]
    raise Fail(f"no key for {c!r} (US-layout ASCII only)")


def key_name(k):
    """KeyboardEvent.code names pass through; a few friendly ones (esc, ctrl, f12, a, 1) are mapped."""
    lk = k.lower()
    if lk in KEY_ALIASES:
        return KEY_ALIASES[lk]
    if re.fullmatch(r"f\d{1,2}", lk):
        return k.upper()
    if len(k) == 1 and k.isascii() and k.isalnum():
        return ("Digit" if k.isdigit() else "Key") + k.upper()
    if not re.fullmatch(r"[A-Z][A-Za-z0-9]+", k) or not k.isascii():
        raise Fail(f"unknown key name {k!r}: use KeyboardEvent.code names (KeyA, Digit1, Enter, ControlLeft, F12)")
    return k


def combo(s):
    return [key_name(k) for k in s.split("+") if k]


ESCAPES = {"n": "\n", "t": "\t", "\\": "\\"}


def unescape(s):
    """\\n \\t \\\\ only; anything else after a backslash is refused rather than guessed."""
    def sub(m):
        if m.group(1) not in ESCAPES:
            raise Fail(f"unknown escape \\{m.group(1)} (\\n \\t \\\\ only; `type -` reads stdin as is)")
        return ESCAPES[m.group(1)]
    return re.sub(r"\\(.)", sub, s)


# ------------------------------------------------------------------------------------------------- info and check

def cmd_info(t, a):
    api = Api(t)
    with contextlib.nullcontext() if a.no_video else WS(api):  # the streamer starts while the GETs run
        ver = api.get("upgrade/version") or {}
        info = api.get("info") or {}
        hid = api.get("hid") or {}
        otg = api.get("system/otg_functions") or {}
        m = Msd(api)
        src = None
        if not a.no_video:
            src = poll(api.source, 4)
            if src and src["signal"]:
                src = wait_fps(api, 3) or src
    out = {
        "kvm": t.name, "host": t.host, "machine": t.machine, "model": ver.get("model"), "firmware": ver.get("version"),
        "kvmd": ((info.get("system") or {}).get("kvmd") or {}).get("version"),
        "auth": (info.get("auth") or {}).get("enabled"),
        "usb_configured": hid.get("connected"), "keyboard_online": (hid.get("keyboard") or {}).get("online"),
        "mouse_online": (hid.get("mouse") or {}).get("online"), "leds": (hid.get("keyboard") or {}).get("leds"),
        "video": src and {k: src.get(k) for k in ("signal", "real_resolution", "captured_fps")},
        "msd": {"connected": bool(m.attached), "image": m.selected, "cdrom": m.drive.get("cdrom"),
                "rw": m.drive.get("rw")},
        "otg": {k: otg.get(k) for k in ("start_cdrom", "start_flash", "enable_keyboard", "enable_mouse")},
    }
    if a.json:
        return print(json.dumps(out, indent=1))
    onoff = lambda v: "on" if v else "off"
    print(f"{t}  {t.host}")
    print(f"  model     {out['model']}, firmware {out['firmware']}, kvmd {out['kvmd']}, auth {onoff(out['auth'])}")
    print("  usb       " + ("configured by the target" if out["usb_configured"] else
                            "NOT configured (target off, or no USB host on that port)")
          + f"; keyboard {'online' if out['keyboard_online'] else 'offline'}")
    if not a.no_video:
        v = out["video"]
        if v is None:
            video = "streamer did not start" + (f" ({api.error})" if api.error else "")
        elif not v["signal"]:
            video = "no HDMI signal (target off, or its output disabled)"
        elif not v["captured_fps"]:
            video = f"{v['real_resolution']}, 0 fps (display asleep? `shot` wakes it)"
        else:
            video = f"{v['real_resolution']}, {v['captured_fps']} fps"
        print(f"  video     {video}")
    print("  media     " + (f"{m.attached} attached as {m.kind()}" if m.attached else "nothing attached"))
    print(f"  gadget    cd slot {onoff(out['otg']['start_cdrom'])}, flash drive {onoff(out['otg']['start_flash'])}")


CHECKS = [("upgrade/version", ["model", "version"]), ("info", ["auth"]), ("hid", ["connected", "keyboard", "mouse"]),
          ("msd", ["drive", "storage"]), ("system/otg_functions", ["start_cdrom", "start_flash", "applying", "ready"]),
          ("streamer", ["streamer"])]


def cmd_check(t, a):
    api = Api(t)
    ok = True

    def res(name, good, detail=""):
        nonlocal ok
        ok &= bool(good)
        print(f"{'PASS' if good else 'FAIL'}  {name}{'  ' + detail if detail else ''}")

    for path, keys in CHECKS:
        try:
            r = api.get(path)
        except Fail as e:
            res(f"GET /api/{path}", False, str(e))
            continue
        missing = [k for k in keys if not isinstance(r, dict) or k not in r]
        res(f"GET /api/{path}", not missing, f"missing {missing}" if missing else "")
        if path == "upgrade/version" and not missing:
            print(f"      {r['model']} {r['version']}")
    try:  # before the websocket: its close stops the streamer, which makes Dropbear drop output for a second
        with Ssh(t) as s:
            out = s.run(f"command -v socat >/dev/null && echo socat-ok; command -v sha256sum >/dev/null && "
                        f"echo sha-ok; test -d {MEDIA} && echo media-ok; "
                        f"test -d {GADGET}/configs/b.1 && echo gadget-ok; true")
        res("ssh root", True)
        res("socat on the KVM (msd upload)", "socat-ok" in out)
        res("sha256sum on the KVM (msd upload --verify)", "sha-ok" in out)
        res(f"media dir {MEDIA}", "media-ok" in out)
        res(f"gadget {GADGET}", "gadget-ok" in out)
    except Fail as e:
        res("ssh root", False, str(e))
    try:
        with WS(api):
            res("websocket /api/ws", True)
            src = poll(api.source, 5)
            res("streamer starts with a client", src is not None,
                f"{src['real_resolution']} signal={src['signal']}" if src else str(api.error or ""))
            if src and src["signal"]:
                try:
                    data = grab_h264(api, 2)
                    res("/streamer/stream sends H.264", b"\0\0\0\1" in data[:64], f"{len(data)} bytes in 2 s")
                except Fail as e:
                    res("/streamer/stream sends H.264", False, str(e))
            else:
                print("SKIP  /streamer/stream: no HDMI signal")
    except Fail as e:
        res("websocket /api/ws", False, str(e))
    sys.exit(0 if ok else 1)


# ---------------------------------------------------------------------------------------------------------- video

def read_chunks(raw, done):
    """What the stream sends, until done() or until it ends or drops (not an error: the caller reopens it)."""
    try:
        while not done():
            d = raw.read1(65536)  # what has arrived; read(n) would wait for n bytes
            if not d:
                return
            yield d
    except (OSError, http.client.HTTPException):
        return


def open_stream(api, tries=6):
    """/streamer/stream, waiting out the 502s while the streamer (re)starts."""
    for i in range(tries):
        try:
            return api.stream()
        except Fail as e:
            if e.code != 502 or i == tries - 1:
                raise
            time.sleep(1)


def grab_h264(api, secs, keep_lit=None):
    """Read the stream for secs seconds; keep_lit() is called about once a second meanwhile."""
    raw = open_stream(api)
    chunks, end = [], time.monotonic() + secs

    def read():
        for d in read_chunks(raw, lambda: time.monotonic() >= end):
            chunks.append(d)
    th = threading.Thread(target=read, daemon=True)
    th.start()
    while th.is_alive() and time.monotonic() < end + 3:
        if keep_lit:
            keep_lit()
        th.join(1)
    raw.close()
    return b"".join(chunks)


def cmd_shot(t, a):
    api = Api(t)
    out = a.out or f"{t.name}-{time.strftime('%Y%m%d-%H%M%S')}.png"
    with WS(api) as ws:
        src, woke = wait_fps(api, 6), False
        if not src and not a.no_wake:
            # No frames: usually the display is asleep (DPMS off when idle). Shift wakes it and types nothing.
            Job(t, None, "note")
            ws.press(["ShiftLeft"])
            src, woke = wait_fps(api, 5), True
        if not src:
            s = api.source() or {}
            raise Fail(f"{t.name}: no picture (hdmi signal {s.get('signal')}, {s.get('real_resolution')})"
                       + (", even after Shift" if woke else ""))
        # hyprlock fades to black again about 2 s after a key: keep it lit until the read is done
        data = grab_h264(api, a.secs, (lambda: ws.press(["ShiftLeft"])) if woke else None)
    if not data:
        raise Fail(f"{t.name}: the stream sent nothing")
    root, ext = os.path.splitext(out)
    tmp = f"{root}.part{ext}"  # an old file of the same name is replaced only by a good new one
    r = subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "h264", "-i", "-", "-update", "1", tmp],
                       input=data, capture_output=True)
    if r.returncode != 0 or not os.path.exists(tmp):
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise Fail(f"ffmpeg: {r.stderr.decode(errors='replace').strip() or 'no image written'}")
    os.replace(tmp, out)
    print(out)


def wait_signal(api, ws, want, timeout):
    """Poll until the HDMI signal (Api.source's `signal`, not source.online) is want. ws keeps the streamer running
    and is reconnected when kvmd drops it; a streamer that is restarting (no source) is not taken as a change."""
    end = time.monotonic() + timeout if timeout else None
    seen = None
    while end is None or time.monotonic() < end:
        src = api.source() if ws.ensure() else None
        if src is not None:
            if src["signal"] != seen:
                log(f"signal {'on' if src['signal'] else 'off'} ({src.get('real_resolution')})")
                seen = src["signal"]
            if seen == want:
                return True
        time.sleep(0.5)
    return False


def cmd_wait(t, a):
    api = Api(t)
    with WS(api) as ws:
        ok = wait_signal(api, ws, a.state == "signal", a.timeout)
    if not ok:
        log(f"timed out after {a.timeout:g} s")
        sys.exit(1)


def cmd_rec(t, a):
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    end = time.monotonic() + a.secs
    done = lambda: stop.is_set() or time.monotonic() >= end
    api = Api(t)
    with WS(api) as ws, open(a.out, "ab") as f, \
            open(a.out + ".idx", "a") if a.index else contextlib.nullcontext() as idx:
        poll(api.source, 5)
        off, opened, failing = f.tell(), 0, False
        while not done():
            if not ws.ensure():
                continue
            try:
                raw = api.stream()
            except Fail as e:
                if e.code and e.code < 500:  # 4xx: no retry helps
                    raise
                if not failing:
                    log(f"stream unavailable, retrying: {e}")
                failing = True
                time.sleep(0.5)
                continue
            failing = False
            opened += 1
            if opened > 1:
                log(f"stream reopened ({opened})")
            with raw:
                for d in read_chunks(raw, done):
                    if idx:
                        idx.write(f"{off} {time.time():.4f}\n")  # arrival time of the bytes at offset off
                    f.write(d)
                    f.flush()
                    off += len(d)
    print(a.out, os.path.getsize(a.out))


# ----------------------------------------------------------------------------------------------- keys and mouse

def cmd_key(t, a):
    combos = [combo(c) for c in a.keys]
    with input_ws(Api(t)) as ws:
        if a.hold:
            ws.hold(combos, a.hold)
        elif a.repeat_for:
            log(f"pressed {ws.tap(combos, a.repeat_for, a.every, a.press_ms / 1000)} times")
        else:
            for c in combos:
                ws.press(c, a.press_ms / 1000)
        time.sleep(0.2)


def cmd_type(t, a):
    text = sys.stdin.read() if a.text == "-" else unescape(a.text)
    keys = [char_keys(c) for c in text]  # refuse the whole text before typing any of it
    with input_ws(Api(t)) as ws:
        for k in keys:
            ws.press(k, a.press_ms / 1000)
        time.sleep(0.2)


def axis(s, size):
    """A coordinate, pixels of an axis of size pixels or N% of it, as kvmd's -32768..32767."""
    frac = float(s[:-1]) / 100 if s.endswith("%") else float(s) / max(size - 1, 1)
    return max(-32768, min(32767, round(frac * 65535) - 32768))


def size_arg(s):
    m = re.fullmatch(r"(\d+)x(\d+)", s.lower())
    if not m:
        raise argparse.ArgumentTypeError("WxH, e.g. 1920x1080")
    return int(m[1]), int(m[2])


def cmd_mouse(t, a):
    api = Api(t)
    if a.action == "scroll":  # over HTTP: no websocket needed
        if len(a.args) != 1 or not re.fullmatch(r"-?\d+", a.args[0]):
            raise Fail("mouse scroll N: N wheel steps, positive is up")
        return api.post("hid/events/send_mouse_wheel", delta_x=0, delta_y=int(a.args[0]))
    if len(a.args) != 2 and not (a.action == "click" and not a.args):
        raise Fail(f"mouse {a.action} X Y" + (" (click without X Y clicks where it is)" if a.action == "click" else ""))
    if not all(re.fullmatch(r"\d+(\.\d+)?%?", c) for c in a.args):
        raise Fail("X and Y are pixels of the captured picture, or N% of it: 960 540, 50% 50%")
    pixels = any(not c.endswith("%") for c in a.args)  # only pixels need the screen size
    with input_ws(api, stream=pixels and not a.size) as ws:
        if a.args:
            w, h = a.size or (capture_size(api) if pixels else (1, 1))
            ws.mouse_abs(axis(a.args[0], w), axis(a.args[1], h))
            time.sleep(0.2)
        if a.action == "click":
            for _ in range(2 if a.double else 1):
                ws.mouse_button(a.button, True)
                time.sleep(0.08)
                ws.mouse_button(a.button, False)
                time.sleep(0.1)
        time.sleep(0.3)


def capture_size(api):
    res = (poll(api.source, 4) or {}).get("resolution") or {}
    if not (res.get("width") and res.get("height")):
        raise Fail(f"{api.t.name}: no capture resolution (no picture?): pass --size WxH or use N%")
    return res["width"], res["height"]


def cmd_boot_menu(t, a):
    spec = a.key or str(t.inv.get("boot_menu") or "")
    if not spec:
        raise Fail(f"{t}: no boot_menu key in the inventory; pass --key")
    hold, keys = spec.startswith("hold "), combo(spec.split()[-1])
    api = Api(t)
    # with --after-nosignal this websocket also keeps the streamer running, or its absence would read as no signal
    with input_ws(api, stream=a.after_nosignal) as ws:
        if a.after_nosignal:
            log("waiting for the signal to drop (the reboot) ...")
            if not wait_signal(api, ws, False, a.timeout):
                raise Fail(f"{t.name}: the signal did not drop within {a.timeout:g} s; no keys sent")
        log(f"{'holding' if hold else 'tapping'} {'+'.join(keys)} for {a.secs:g} s")
        if hold:
            ws.hold([keys], a.secs)
        else:
            ws.tap([keys], a.secs, a.every, 0.1)
        time.sleep(0.2)


# ----------------------------------------------------------------------------------------------- virtual media

def human(n):
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or u == "TB":
            return f"{n:.1f} {u}" if u != "B" else f"{n} B"
        n /= 1000


class Msd:
    """kvmd's virtual-media state, read once: the drive, the images, free space, which image is selected and
    which one is attached (selected and connected)."""

    def __init__(self, api):
        m = api.get("msd") or {}
        self.drive = m.get("drive") or {}
        st = m.get("storage") or {}
        self.images = st.get("images") or {}
        part = (st.get("parts") or {}).get("") or {}
        self.free, self.size = part.get("free") or 0, part.get("size") or 0
        self.selected = (self.drive.get("image") or {}).get("name")
        self.attached = self.selected if self.drive.get("connected") else None

    def kind(self):
        d = self.drive
        return f"{'CD-ROM' if d.get('cdrom') else 'disk'}, {'writable' if d.get('rw') else 'read-only'}"


NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._+-]*")


def check_name(name):
    """Image names end up in shell commands on the KVM (quoted as well): a plain file name only."""
    if not NAME.fullmatch(name):
        raise Fail(f"bad image name {name!r}: letters, digits and . _ + - only, not starting with . or -")


def cmd_msd_ls(t, a):
    m = Msd(Api(t))
    if a.json:
        return print(json.dumps({"drive": m.drive, "images": m.images, "free": m.free}, indent=1))
    for name in sorted(m.images):
        im = m.images[name]
        print(f"{im.get('size', 0):>15,}  {time.strftime('%F %H:%M', time.localtime(im.get('mod_ts', 0)))}  {name}"
              + ("" if im.get("complete", True) else "  (incomplete)")
              + (f"  <- attached as {m.kind()}" if name == m.attached else ""))
    if not m.images:
        print("(no images)")
    print(f"free {human(m.free)} of {human(m.size)}")


def msd_remove(api, name):
    """kvmd's remove answers before the file is gone; a write of the same name right after it is refused."""
    api.post("msd/remove", image=name)
    if not poll(lambda: name not in Msd(api).images, 15):
        raise Fail(f"{api.t.name}: kvmd still lists {name} 15 s after removing it")


def cmd_msd_upload(t, a):
    name = a.name or os.path.basename(a.file)
    check_name(name)
    size = os.stat(a.file).st_size
    api = Api(t)
    m = Msd(api)
    if m.attached == name:
        raise Fail(f"{name} is attached on {t.name}: detach it first")
    if name in m.images and not a.force:
        raise Fail(f"{name} already exists on {t.name} ({m.images[name].get('size'):,} bytes): --force replaces it")
    if size > m.free + m.images.get(name, {}).get("size", 0):
        raise Fail(f"not enough space on {t.name}: {size:,} > {m.free:,} bytes free (ipkvmctl msd {t.name} rm NAME)")
    t0 = time.monotonic()
    if a.http:
        if name in m.images:  # kvmd's write refuses an existing name
            msd_remove(api, name)
        upload_http(api, a.file, name, size)
    else:
        upload_socat(t, a.file, name, size)
    dt = time.monotonic() - t0
    log(f"{name}: {size:,} bytes in {dt:.1f} s, {size / dt / 1e6:.1f} MB/s")
    # kvmd rescans the folder, and may list a file mid-copy at a partial size
    if not poll(lambda: Msd(api).images.get(name, {}).get("size") == size, 60, every=1):
        raise Fail(f"kvmd on {t.name} does not list {name} at {size:,} bytes after 60 s")
    log(f"kvmd lists {name} at {size:,} bytes")
    if a.verify:
        log("sha256 on both sides ...")
        with Ssh(t) as s:
            theirs = s.run(f"sha256sum {shlex.quote(f'{MEDIA}/{name}')}", timeout=3600).split()[0]
        with open(a.file, "rb") as f:
            ours = hashlib.file_digest(f, "sha256").hexdigest()
        if theirs != ours:
            raise Fail(f"sha256 mismatch: {ours} here, {theirs} on {t.name}")
        log(f"sha256 {ours} matches")
    print(name)


def progress(size):
    """report(done): a progress line every 5 s on a terminal, every 30 s otherwise."""
    t0 = last = time.monotonic()

    def report(done):
        nonlocal last
        now = time.monotonic()
        if now - last >= (5 if sys.stderr.isatty() else 30):
            last = now
            log(f"{done * 100 // max(size, 1)}%  {human(done)} of {human(size)}, {done / (now - t0) / 1e6:.0f} MB/s")
    return report


def upload_socat(t, path, name, size):
    """socat on the KVM writing what arrives on a TCP port: ~60-100 MB/s against ~25 MB/s for kvmd's
    /api/msd/write. Plain TCP, unencrypted: trusted networks only. Each upload takes a free port and its own pid file,
    and kills a socat only after /proc shows it is still that listener."""
    dest = shlex.quote(f"{MEDIA}/{name}")
    with Ssh(t) as s:
        for _ in range(3):  # a port another upload holds makes socat exit: take another
            port = random.randrange(5300, 5400)
            pf = f"/tmp/ipkvmctl-upload-{port}-{os.urandom(4).hex()}.pid"
            ours = (f"p=$(cat {pf} 2>/dev/null) && tr '\\0' ' ' </proc/$p/cmdline 2>/dev/null "
                    f"| grep -q TCP-LISTEN:{port},")
            # idempotent, as Ssh.run may repeat it: a repeat finds its own socat listening
            if "listening" in s.run(f"{ours} || {{ nohup socat -u TCP-LISTEN:{port},reuseaddr OPEN:{dest},creat,trunc "
                                    f">/dev/null 2>&1 & echo $! > {pf}; sleep 0.5; }}; {ours} && echo listening",
                                    check=False):
                break
            s.run(f"rm -f {pf}", check=False)
        else:
            raise Fail(f"{t.name}: socat did not start listening (3 ports tried)")
        cleanup = f"{ours} && kill $p; rm -f {pf}"
        connected = done = False
        try:
            with socket.create_connection((t.host, port), timeout=10) as sock, open(path, "rb") as f:
                connected, off, report = True, 0, progress(size)
                while off < size:
                    n = sock.sendfile(f, off, min(64 << 20, size - off))
                    if not n:
                        raise Fail(f"{path} shrank during the upload")
                    off += n
                    report(off)
                sock.shutdown(socket.SHUT_WR)
                sock.settimeout(120)
                sock.recv(1)  # socat closes once it has written everything
            done = True
        except OSError as e:
            raise Fail(f"{t.name}: upload: {e}") from None
        finally:
            if not done:  # failed, or interrupted (Ctrl-C, SIGTERM): stop socat, drop the partial image
                try:
                    s.run(f"{cleanup}; {f'rm -f {dest}; ' if connected else ''}true", check=False)
                except Fail as e:
                    log(f"cleaning up socat on {t.name} failed too: {e}")
        got = int(s.run(f"{cleanup}; sync; stat -c %s {dest}").strip() or 0)
    if got != size:
        raise Fail(f"size mismatch on {t.name}: {got:,} of {size:,} bytes")


def upload_http(api, path, name, size):
    """kvmd's own /api/msd/write: no ssh needed, ~25 MB/s."""
    c = http.client.HTTPSConnection(api.t.host, context=CTX, timeout=600)
    try:
        c.putrequest("POST", "/api/msd/write?" + urllib.parse.urlencode({"image": name}))
        for k, v in {"Content-Length": str(size), "Content-Type": "application/octet-stream", **api.headers()}.items():
            c.putheader(k, v)
        c.endheaders()
        done, report = 0, progress(size)
        with open(path, "rb") as f:
            while chunk := f.read(4 << 20):
                c.send(chunk)
                done += len(chunk)
                report(done)
        r = c.getresponse()
        body = r.read()
    except (OSError, http.client.HTTPException) as e:
        raise Fail(f"{api.t.name}: POST /api/msd/write: {e}") from None
    finally:
        c.close()
    if r.status != 200:
        raise Fail(f"{api.t.name}: POST /api/msd/write: HTTP {r.status}: {kvmd_error(body, r.reason)}", r.status)


def set_otg(api, **want):
    cur = api.get("system/otg_functions") or {}
    change = {k: str(v).lower() for k, v in want.items() if cur.get(k) != v}
    if not change:
        return False
    log("gadget: " + ", ".join(f"{k}={v}" for k, v in change.items()) + " (the target sees a USB re-plug)")
    api.post("system/otg_functions", **change)

    def applied():
        cur = api.get("system/otg_functions") or {}
        if cur.get("apply_error"):
            raise Fail(f"{api.t.name}: otg_functions: {cur['apply_error']}")
        return not cur.get("applying") and cur.get("ready")
    time.sleep(1)
    if not poll(applied, 30, every=1):
        raise Fail(f"{api.t.name}: otg_functions still applying after 30 s")
    return True


def cmd_msd_attach(t, a):
    api = Api(t)
    m = Msd(api)
    if a.name not in m.images:
        raise Fail(f"no image {a.name!r} on {t.name} (ipkvmctl msd {t.name} ls)")
    cd = a.cd if a.cd is not None else a.name.lower().endswith(".iso")
    if a.rw and cd:
        raise Fail("--rw is for a disk; a CD-ROM is read-only (add --disk)")
    if m.attached:
        if not a.force:
            rw = " (rw: maybe a running OS root)" if m.drive.get("rw") else ""
            raise Fail(f"{m.attached} is attached on {t.name}{rw}: detach it first or pass --force")
        log(f"detaching {m.attached}")
        api.post("msd/set_connected", connected=0)
    # mass_storage.0 ("Optical Drive") is kvmd's image slot whatever cdrom= says; start_flash adds GL.iNet's empty
    # File Sharing "Flash Drive" as another LUN, which a bootloader may take as the first disk and stop at.
    set_otg(api, start_cdrom=True, **({} if cd else {"start_flash": False}))
    api.post("msd/set_params", image=a.name, cdrom=int(cd), rw=int(a.rw))
    api.post("msd/set_connected", connected=1)
    m = Msd(api)
    log(f"{m.attached} attached as {m.kind()}; a running OS on {t.machine or 'the target'} mounts it now")
    if a.storage_first:
        usb_order(t, "storage-first")


def cmd_msd_detach(t, a):
    api = Api(t)
    m = Msd(api)
    if not m.attached:
        return log("nothing attached")
    if m.drive.get("rw") and a.name != m.attached and not a.force:
        raise Fail(f"{m.attached} is attached writable (an OS may run from it): name it to detach "
                   f"(ipkvmctl msd {t.name} detach {m.attached})")
    if a.name and a.name != m.attached and not a.force:
        raise Fail(f"{m.attached} is attached, not {a.name}")
    api.post("msd/set_connected", connected=0)
    log(f"detached {m.attached}; a target that mounted it keeps a stale mount: umount it there")


def cmd_msd_rm(t, a):
    api = Api(t)
    m = Msd(api)
    if a.name not in m.images:
        raise Fail(f"no image {a.name!r} on {t.name}")
    if m.attached == a.name:
        raise Fail(f"{a.name} is attached: detach it first")
    if m.selected == a.name:  # selected but not connected: unselect before removing
        api.post("msd/set_params", image="")
    msd_remove(api, a.name)
    log(f"removed {a.name}")


# ------------------------------------------------------------------------------------------------------ usb gadget

FUNCS = ["hid.usb0", "hid.usb1", "hid.usb2", "mass_storage.0"]


def usb_state(t):
    with Ssh(t) as s:
        out = s.run(f"""G={GADGET}; C=$G/configs/b.1
for u in /sys/class/udc/*; do echo "udc $(basename $u) $(cat $u/state)"; done
echo "links $(ls -U $C | grep -E '^(hid|mass_storage|uvc|uac|mtp|acm|ecm|rndis)' | tr '\\n' ' ')"
for f in $G/functions/mass_storage.*; do l=$f/lun.0; [ -d $l ] || continue
  echo "lun $(basename $f)|$(cat $l/file)|$(cat $l/cdrom)|$(cat $l/ro)|$(cat $l/inquiry_string 2>/dev/null)"; done""")
    st = {"udc": {}, "links": [], "luns": []}
    for line in out.splitlines():
        kind, _, rest = line.partition(" ")
        if kind == "udc":
            n, _, state = rest.partition(" ")
            st["udc"][n] = state
        elif kind == "links":
            st["links"] = rest.split()
        elif kind == "lun":
            f, file, cd, ro, inq = (rest.split("|") + [""] * 5)[:5]
            st["luns"].append({"function": f, "file": file, "cdrom": cd == "1", "ro": ro == "1", "inquiry": inq})
    # `ls -U` lists the newest link first, and the first linked function is the gadget's interface 0
    st["interfaces"] = list(reversed(st["links"]))
    return st


UDC_STATES = {"configured": "the target's USB host configured the gadget",
              "not attached": "no USB host (target off, or no VBUS on that port)",
              "default": "reset by a host that never finished enumerating"}


def cmd_usb(t, a):
    if a.action == "order":
        if not a.order:
            raise Fail("usb order storage-first|kvmd")
        return usb_order(t, a.order)
    if a.order:
        raise Fail(f"usb state takes no argument (usb order {a.order}?)")
    st = usb_state(t)
    if a.json:
        return print(json.dumps(st, indent=1))
    for n, state in st["udc"].items():
        print(f"udc        {n}: {state}" + (f"  ({UDC_STATES[state]})" if state in UDC_STATES else ""))
    print("interfaces " + ", ".join(f"{i}={f}" for i, f in enumerate(st["interfaces"])))
    for l in st["luns"]:
        print(f"{l['function']:<15} {'linked' if l['function'] in st['links'] else 'not linked'}, "
              f"{l['inquiry'].strip() or '-'}, {'cdrom' if l['cdrom'] else 'disk'}, {'ro' if l['ro'] else 'rw'}, "
              f"file {l['file'] or '(none)'}")
    ifs = st["interfaces"]
    if ifs and not ifs[0].startswith("mass_storage") and any(f.startswith("mass_storage") for f in ifs):
        print("note: storage is not interface 0, so U-Boot and other bootloaders that probe only the first interface "
              "miss it: ipkvmctl usb TARGET order storage-first")


def usb_order(t, order):
    """Relink the gadget's functions: storage first makes it interface 0 (U-Boot probes only that one; the HID
    keyboard is then invisible to U-Boot). kvmd restores its own order on any otg_functions change. Not retried
    when the KVM drops the output: each run re-plugs the target's USB, so the result is read back instead."""
    first = ["mass_storage.0"] if order == "storage-first" else []
    order_list = " ".join(first + [f for f in FUNCS if f not in first])
    try:
        with Ssh(t) as s:
            out = s.run(f"""set -e; G={GADGET}; C=$G/configs/b.1; udc=$(cat $G/UDC)
echo "" > $G/UDC
for f in {' '.join(FUNCS)}; do [ -L $C/$f ] && rm $C/$f; done
for f in {order_list}; do [ -e $G/functions/$f ] && ln -s $G/functions/$f $C/$f; done
echo "$udc" > $G/UDC
ls -U $C | grep -E '^(hid|mass_storage)' | tr '\\n' ' '""", retry=False)
        interfaces = list(reversed(out.split()))
    except Dropped:
        interfaces = usb_state(t)["interfaces"]
    log(f"gadget relinked ({order}); interfaces now: {', '.join(interfaces)} (the target saw a re-plug)")


def cmd_ssh(t, a):
    cmd = a.remote[1:] if a.remote[:1] == ["--"] else a.remote
    with Ssh(t) as s:
        r = subprocess.run(s.argv(*([shlex.join(cmd)] if len(cmd) > 1 else cmd), tty=not cmd and sys.stdin.isatty()),
                           env=s.env)
    sys.exit(r.returncode)


def cmd_jobs():
    js = jobs_live()
    for j in js:
        print(f"{j['kvm']:<8} pid {j['pid']:<8} since {j['since']}  {j['what']}")
    if not js:
        print("no ipkvmctl jobs running")


# ------------------------------------------------------------------------------------------------------------ CLI

def parser():
    p = argparse.ArgumentParser(prog="ipkvmctl", description=__doc__.split("\n\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__.split("\n", 2)[2])
    p.add_argument("--version", action="version", version=f"ipkvmctl {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    def command(name, **kw):  # every command but jobs: TARGET is its first argument
        s = sub.add_parser(name, **kw)
        s.add_argument("target", metavar="TARGET", help="a KVM's host name or address, or a machine in the inventory")
        return s
    # job=: what the command does about other ipkvmctl jobs on the KVM (class Job)

    s = command("info", help="state at a glance")
    s.add_argument("--json", action="store_true")
    s.add_argument("--no-video", action="store_true", help="skip starting the streamer to read the signal")
    s.set_defaults(fn=cmd_info, job=None)

    s = command("check", help="probe the API routes and ssh this tool needs")
    s.set_defaults(fn=cmd_check, job=None)

    s = command("shot", help="screenshot")
    s.add_argument("out", nargs="?", help="output file, .png or .jpg (default kvmN-<time>.png)")
    s.add_argument("--no-wake", action="store_true", help="never press Shift to wake a sleeping display")
    s.add_argument("--secs", type=float, default=2.5, help="seconds of stream to read (default 2.5)")
    s.set_defaults(fn=cmd_shot, job=None)  # notes other jobs itself, when it presses Shift

    s = command("key", help="press keys", description="Each argument is one key or chord (a+b). Names are "
                       "KeyboardEvent.code (KeyA Digit1 Enter Escape F12 ControlLeft ArrowDown); esc, ctrl, alt, "
                       "shift, super, f12, a and 1 are accepted too.")
    s.add_argument("keys", nargs="+")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--hold", type=float, metavar="SECS", help="keep the keys down for SECS")
    g.add_argument("--repeat-for", type=float, metavar="SECS", help="press them over and over for SECS")
    s.add_argument("--every", type=float, default=0.3, help="pause between repeats (default 0.3 s)")
    s.add_argument("--press-ms", type=int, default=50,
                   help="how long each press is held (default 50; a Mac's boot picker wants 150)")
    s.add_argument("--force", action="store_true", help="run even when another job sends input to this KVM")
    s.set_defaults(fn=cmd_key, job=lambda a: "input" if a.hold or a.repeat_for else "note")

    s = command("type", help="type text (US layout)")
    s.add_argument("text", help="text with \\n \\t \\\\ escapes, or - for stdin as is")
    s.add_argument("--press-ms", type=int, default=50)
    s.add_argument("--force", action="store_true", help="run even when another job sends input to this KVM")
    s.set_defaults(fn=cmd_type, job="input")

    s = command("mouse", help="mouse: move X Y | click [X Y] | scroll N",
                       description="X and Y are pixels of the captured picture, or N%% of its width/height.")
    s.add_argument("action", choices=["move", "click", "scroll"])
    s.add_argument("args", nargs="*")
    s.add_argument("--button", default="left", choices=["left", "right", "middle"])
    s.add_argument("--double", action="store_true")
    s.add_argument("--size", type=size_arg, metavar="WxH",
                   help="the target's screen size, when it differs from the capture's")
    s.set_defaults(fn=cmd_mouse, job="note")

    s = command("boot-menu", help="press the machine's firmware boot-menu key through a boot")
    s.add_argument("--key", help="key or 'hold KEY' (default: the inventory's boot_menu)")
    s.add_argument("--secs", type=float, default=30, help="for how long (default 30)")
    s.add_argument("--every", type=float, default=0.4)
    s.add_argument("--after-nosignal", action="store_true",
                   help="wait for the HDMI signal to drop first (start it, then reboot the machine)")
    s.add_argument("--timeout", type=float, default=3600, help="for --after-nosignal (default 3600 s)")
    s.add_argument("--force", action="store_true")
    s.set_defaults(fn=cmd_boot_menu, job="input")

    s = command("rec", help="record the H.264 stream")
    s.add_argument("secs", type=float)
    s.add_argument("out")
    s.add_argument("--index", action="store_true", help="also write OUT.idx: 'offset arrival_time' per chunk")
    s.set_defaults(fn=cmd_rec, job="job")

    s = command("wait", help="wait for the HDMI signal to come (signal) or go (nosignal)")
    s.add_argument("state", choices=["signal", "nosignal"])
    s.add_argument("--timeout", type=float, default=0, help="seconds, 0 = forever (default); exit 1 on timeout")
    s.set_defaults(fn=cmd_wait, job="job")

    s = command("msd", help="virtual media")
    ms = s.add_subparsers(dest="msd_cmd", metavar="ls|upload|attach|detach|rm")
    s.set_defaults(fn=cmd_msd_ls, json=False, job=None)
    x = ms.add_parser("ls", help="images on the KVM")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_msd_ls, job=None)
    x = ms.add_parser("upload", help="copy a file into the KVM's media storage")
    x.add_argument("file")
    x.add_argument("name", nargs="?")
    x.add_argument("--force", action="store_true", help="replace an image of the same name")
    x.add_argument("--http", action="store_true", help="kvmd's /api/msd/write (no ssh, ~25 MB/s) instead of socat")
    x.add_argument("--verify", action="store_true", help="compare sha256 afterwards (slow on the KVM)")
    x.set_defaults(fn=cmd_msd_upload, job="job")
    x = ms.add_parser("attach", help="attach an image: a CD-ROM (.iso default) or a USB disk",
                      description="Attach right before the target boots from it: a running OS mounts it at once.")
    x.add_argument("name")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--cd", dest="cd", action="store_true", default=None, help="as a CD-ROM (default for .iso)")
    g.add_argument("--disk", dest="cd", action="store_false", help="as a USB disk (default for other files)")
    x.add_argument("--rw", action="store_true", help="writable disk (an OS root on it needs this)")
    x.add_argument("--storage-first", action="store_true",
                   help="make storage USB interface 0 for U-Boot (which then has no keyboard)")
    x.add_argument("--force", action="store_true", help="replace an image that is attached")
    x.set_defaults(fn=cmd_msd_attach, job="note")
    x = ms.add_parser("detach", help="disconnect the attached image")
    x.add_argument("name", nargs="?", help="required when it is attached writable")
    x.add_argument("--force", action="store_true")
    x.set_defaults(fn=cmd_msd_detach, job="note")
    x = ms.add_parser("rm", help="delete an image from the KVM")
    x.add_argument("name")
    x.set_defaults(fn=cmd_msd_rm, job="note")

    s = command("usb", help="USB gadget: state | order storage-first|kvmd")
    s.add_argument("action", nargs="?", default="state", choices=["state", "order"])
    s.add_argument("order", nargs="?", choices=["storage-first", "kvmd"])
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_usb, job=lambda a: "note" if a.action == "order" else None)

    s = command("ssh", help="root shell or command on the KVM")
    s.add_argument("remote", nargs=argparse.REMAINDER, metavar="CMD")
    s.set_defaults(fn=cmd_ssh, job=None)

    s = sub.add_parser("jobs", help="ipkvmctl jobs running on this computer")
    s.set_defaults(fn=None, job=None)
    p.commands = set(sub.choices)
    return p


def reorder(argv):
    """The old order, TARGET COMMAND, still works (with a note): scripts written for it keep running."""
    cmds = parser().commands
    if len(argv) >= 2 and argv[0] not in cmds and not argv[0].startswith("-") and argv[1] in cmds - {"jobs"}:
        log(f"note: the command comes first now: ipkvmctl {shlex.join([argv[1], argv[0]] + argv[2:])}")
        return [argv[1], argv[0]] + argv[2:]
    return argv


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # run the cleanups: job file, socat on the KVM
    try:
        argv = reorder(argv)
        a = parser().parse_args(argv or ["--help"])
        if a.cmd == "jobs":
            return cmd_jobs()
        t = resolve(a.target)
        kind = a.job(a) if callable(a.job) else a.job
        with Job(t, shlex.join(argv[:1] + argv[2:]), kind, getattr(a, "force", False)):
            a.fn(t, a)
    except Fail as e:
        print(f"ipkvmctl: {e}", file=sys.stderr)
        sys.exit(1)
    except (OSError, subprocess.SubprocessError) as e:  # a local file, ffmpeg or ssh missing, a full disk
        print(f"ipkvmctl: {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
