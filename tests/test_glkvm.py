"""Offline tests: everything that needs no KVM. Run: python3 -m unittest discover -s tests"""
import importlib.util, json, os, socket, subprocess, sys, tempfile, threading, time, unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
# Not the user's own settings: no config file, no GLKVM_* from the environment.
for _key in [k for k in os.environ if k.startswith("GLKVM_")]:
    del os.environ[_key]
os.environ["GLKVM_CONFIG"] = os.devnull
import glkvm  # noqa: E402

glkvm.PASSWORD = "test"

HAVE_YAML = importlib.util.find_spec("yaml") is not None

INV = """\
all:
  children:
    machines:
      vars:
        ansible_user: root
      hosts:
        oldlaptop:
          model: Some Laptop
          kvm: null
        spare:
          kvm:
        desktop:
          kvm: kvm5
          boot_menu: F11  # its firmware's boot-menu key
        nuc:
          kvm: kvm2
        multi:
          kvm: kvm12:3
    kvms:
      hosts:
        kvm2:
          model: Sipeed NanoKVM
          tool: nanokvm
        kvm5:
          model: GL.iNet Comet PoE (GL-RM1PE)
          tool: glkvm
        kvm12:
          tool: glkvm
"""


class Inventory(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".yaml")
        with os.fdopen(fd, "w") as f:
            f.write(INV)
        patcher = mock.patch.object(glkvm, "DOMAIN", ".example")
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        os.unlink(self.path)

    def readers(self):
        return [glkvm.read_inventory_flat(self.path)] + ([glkvm.read_inventory(self.path)] if HAVE_YAML else [])

    @unittest.skipUnless(HAVE_YAML, "PyYAML not installed for this Python")
    def test_readers_agree(self):
        flat, real = self.readers()
        self.assertEqual(flat, real)

    def test_readers(self):
        for inv in self.readers():
            self.assertEqual(inv["desktop"]["kvm"], "kvm5")
            self.assertEqual(inv["desktop"]["boot_menu"], "F11")
            self.assertIsNone(inv["oldlaptop"]["kvm"])
            self.assertIsNone(inv["spare"]["kvm"])
            self.assertEqual(inv["kvm2"]["tool"], "nanokvm")
            self.assertNotIn("ansible_user", inv)

    def test_resolve(self):
        for inv in self.readers():
            t = glkvm.resolve("desktop", inv)
            self.assertEqual((t.name, t.host, t.machine, t.inv.get("boot_menu")),
                             ("kvm5", "kvm5.example", "desktop", "F11"))
            t = glkvm.resolve("kvm5", inv)
            self.assertEqual((t.host, t.machine), ("kvm5.example", "desktop"))
            self.assertEqual(glkvm.resolve("kvm5.example", inv).name, "kvm5")
            self.assertEqual(glkvm.resolve("192.0.2.10", inv).host, "192.0.2.10")
            t = glkvm.resolve("comet", inv)  # any KVM by its host name, inventory or not
            self.assertEqual((t.name, t.host, t.machine), ("comet", "comet.example", None))
            for arg, msg in [("oldlaptop", "no KVM"), ("spare", "no KVM"), ("nuc", "nanokvm"), ("kvm2", "nanokvm"),
                             ("multi", "port 3"), ("kvm12:3", "no ports"), ("kvm5.example:443", "no ports"),
                             ("fe80::1", "IPv6"), ("no such", "bad target"), ("-x", "bad target")]:
                with self.assertRaisesRegex(glkvm.Fail, msg):
                    glkvm.resolve(arg, inv)

    def test_no_inventory(self):
        self.assertEqual(glkvm.read_inventory(self.path + ".missing"), {})
        with mock.patch.object(glkvm, "DOMAIN", ""):
            self.assertEqual(glkvm.resolve("comet", {}).host, "comet")


class Config(unittest.TestCase):
    def test_file_and_environment(self):
        with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False) as f:
            f.write("# glkvm\nGLKVM_DOMAIN=.example\nexport GLKVM_PASSWORD='s3cret'\nnonsense\n")
        self.addCleanup(os.unlink, f.name)
        conf = glkvm.read_config(f.name)
        self.assertEqual(conf, {"GLKVM_DOMAIN": ".example", "GLKVM_PASSWORD": "s3cret"})
        self.assertEqual(glkvm.read_config(f.name + ".missing"), {})
        with mock.patch.dict(os.environ, {"GLKVM_DOMAIN": ".other"}):
            self.assertEqual(glkvm.setting(conf, "GLKVM_DOMAIN"), ".other")
        with mock.patch.dict(os.environ, {"GLKVM_DOMAIN": ""}):
            self.assertEqual(glkvm.setting(conf, "GLKVM_DOMAIN"), ".example")
        self.assertEqual(glkvm.setting(conf, "GLKVM_INVENTORY", "x"), "x")

    def test_password(self):
        with mock.patch.object(glkvm, "PASSWORD", ""), mock.patch.object(glkvm.sys.stdin, "isatty", lambda: False):
            with self.assertRaisesRegex(glkvm.Fail, "GLKVM_PASSWORD"):
                glkvm.password()
        with mock.patch.object(glkvm, "PASSWORD", "pw"):
            self.assertEqual(glkvm.password(), "pw")


class Keys(unittest.TestCase):
    def test_chars(self):
        self.assertEqual(glkvm.char_keys("a"), ["KeyA"])
        self.assertEqual(glkvm.char_keys("A"), ["ShiftLeft", "KeyA"])
        self.assertEqual(glkvm.char_keys("7"), ["Digit7"])
        self.assertEqual(glkvm.char_keys("\n"), ["Enter"])
        self.assertEqual(glkvm.char_keys("|"), ["ShiftLeft", "Backslash"])
        for bad in ("é", "ä", "€", "٣"):
            with self.assertRaises(glkvm.Fail):
                glkvm.char_keys(bad)

    def test_unescape(self):
        self.assertEqual(glkvm.unescape("a\\nb\\tc\\\\d é"), "a\nb\tc\\d é")
        for bad in ("\\x41", "\\r"):
            with self.assertRaises(glkvm.Fail):
                glkvm.unescape(bad)

    def test_names(self):
        self.assertEqual(glkvm.combo("ControlLeft+AltLeft+F2"), ["ControlLeft", "AltLeft", "F2"])
        self.assertEqual(glkvm.combo("ctrl+alt+f2"), ["ControlLeft", "AltLeft", "F2"])
        self.assertEqual(glkvm.combo("esc"), ["Escape"])
        self.assertEqual(glkvm.combo("a"), ["KeyA"])
        self.assertEqual(glkvm.combo("1"), ["Digit1"])
        for bad in ("not a key", "٣", "²", "Kéy"):
            with self.assertRaises(glkvm.Fail):
                glkvm.combo(bad)


class Frames(unittest.TestCase):
    def unmask(self, f):
        n, hl = f[1] & 0x7F, 2
        if n == 126:
            n, hl = int.from_bytes(f[2:4], "big"), 4
        elif n == 127:
            n, hl = int.from_bytes(f[2:10], "big"), 10
        mk = f[hl:hl + 4]
        return f[0], bytes(c ^ mk[i % 4] for i, c in enumerate(f[hl + 4:hl + 4 + n]))

    def test_sizes(self):
        for n in (0, 5, 125, 126, 65535, 65536):
            p = os.urandom(n)
            b0, got = self.unmask(glkvm.frame(p))
            self.assertEqual((b0, got), (0x82, p))
        self.assertEqual(glkvm.frame(b"", op=0xA)[0], 0x8A)

    def test_reader_answers_pings(self):
        """kvmd drops a client that does not answer its pings, and the video streamer with it."""
        ours, kvmd = socket.socketpair()
        ws = glkvm.WS.__new__(glkvm.WS)
        ws.api, ws.s, ws.rest, ws.lock, ws.alive = glkvm.Api(glkvm.Target("kvm5", "kvm5.example")), ours, b"", \
            threading.Lock(), True
        th = threading.Thread(target=ws._reader, daemon=True)
        th.start()
        kvmd.sendall(bytes([0x89, 3]) + b"abc")  # ping from the server: unmasked
        kvmd.settimeout(2)
        b0, payload = self.unmask(kvmd.recv(64))
        self.assertEqual((b0, payload), (0x8A, b"abc"))
        kvmd.sendall(bytes([0x88, 0]))  # close
        th.join(2)
        self.assertFalse(ws.alive)
        with self.assertRaisesRegex(glkvm.Fail, "closed the websocket"):
            ws.key("KeyA", True)
        ours.close()
        kvmd.close()


class Mouse(unittest.TestCase):
    def test_axis(self):
        self.assertEqual(glkvm.axis("0", 1920), -32768)
        self.assertEqual(glkvm.axis("1919", 1920), 32767)
        self.assertEqual(glkvm.axis("5000", 1920), 32767)
        self.assertEqual(glkvm.axis("50%", 1), 0)
        self.assertEqual(glkvm.axis("100%", 1), 32767)
        self.assertEqual(glkvm.axis("50%", 1920), glkvm.axis("50%", 1))  # percent needs no screen size

    def test_size(self):
        self.assertEqual(glkvm.size_arg("1920x1080"), (1920, 1080))
        with self.assertRaises(Exception):
            glkvm.size_arg("1920")


class FakeApi(glkvm.Api):
    def __init__(self, answers):
        super().__init__(glkvm.Target("kvm5", "kvm5.example"))
        self.answers = answers

    def get(self, path, **params):
        a = self.answers[path]
        if isinstance(a, Exception):
            raise a
        return a


class Source(unittest.TestCase):
    def source(self, hdmi, rr):
        st = {"source": {"online": True, "real_resolution": rr, "captured_fps": 0}}
        if hdmi is not None:
            st["hdmi"] = {"signal": hdmi}
        return FakeApi({"streamer": {"streamer": st}}).source()["signal"]

    def test_signal(self):
        """source.online stays true with no HDMI input: the signal comes from hdmi.signal and real_resolution."""
        self.assertTrue(self.source(True, "2560x1440@60"))
        self.assertFalse(self.source(False, "no_signal"))
        self.assertFalse(self.source(True, "no_signal"))
        self.assertFalse(self.source(False, "1920x1080@60"))
        self.assertTrue(self.source(None, "1920x1080@60"))
        self.assertFalse(self.source(None, "no_signal"))

    def test_no_streamer(self):
        self.assertIsNone(FakeApi({"streamer": {"streamer": None}}).source())
        api = FakeApi({"streamer": glkvm.Fail("refused")})
        self.assertIsNone(api.source())
        self.assertEqual(str(api.error), "refused")


class MsdState(unittest.TestCase):
    MSD = {"drive": {"connected": True, "cdrom": False, "rw": True, "image": {"name": "pi.img"}},
           "storage": {"images": {"pi.img": {"size": 10}, "x.iso": {"size": 20}},
                       "parts": {"": {"free": 5, "size": 50}}}}

    def test_snapshot(self):
        m = glkvm.Msd(FakeApi({"msd": self.MSD}))
        self.assertEqual((m.attached, m.selected, m.free, m.size, sorted(m.images)),
                         ("pi.img", "pi.img", 5, 50, ["pi.img", "x.iso"]))
        self.assertEqual(m.kind(), "disk, writable")
        m = glkvm.Msd(FakeApi({"msd": dict(self.MSD, drive=dict(self.MSD["drive"], connected=False))}))
        self.assertEqual((m.attached, m.selected), (None, "pi.img"))
        m = glkvm.Msd(FakeApi({"msd": {}}))
        self.assertEqual((m.attached, m.images, m.free), (None, {}, 0))

    def test_names(self):
        for ok in ("distro-3f59a9d4-edge.iso", "k17_pi5.img", "a+b.iso", "1.iso"):
            glkvm.check_name(ok)
        for bad in ("", "x;reboot", "a(1).iso", "a,b.iso", "*.iso", "a b.iso", ".hidden", "-rf", "a/b", "x\n"):
            with self.assertRaises(glkvm.Fail, msg=bad):
                glkvm.check_name(bad)


class SshRun(unittest.TestCase):
    """The Comet's Dropbear loses a session's output for a second after the streamer stops: the markers catch it."""

    def run_with(self, outputs, **kw):
        calls = []

        def fake(argv, **_):
            calls.append(argv)
            out, rc = outputs[len(calls) - 1]
            return subprocess.CompletedProcess(argv, rc, out, "")
        with glkvm.Ssh(glkvm.Target("kvm5", "kvm5.example")) as s, mock.patch.object(glkvm.subprocess, "run", fake), \
                mock.patch.object(glkvm.time, "sleep"):
            return s.run("echo hi", **kw), len(calls)

    def ok(self, body, rc=0):
        return f"{glkvm.Ssh.BEGIN}\n{body}{glkvm.Ssh.END}{rc}\n", 0

    def test_markers(self):
        self.assertEqual(self.run_with([self.ok("hi\n")]), ("hi\n", 1))

    def test_dropped_output_is_retried(self):
        self.assertEqual(self.run_with([("", 0), ("hi\n", 0), self.ok("hi\n")]), ("hi\n", 3))

    def test_dropped_output_without_retry(self):
        with self.assertRaises(glkvm.Dropped):
            self.run_with([("", 0)], retry=False)

    def test_exit_status(self):
        with self.assertRaisesRegex(glkvm.Fail, "exit 3"):
            self.run_with([self.ok("oops\n", 3)])
        self.assertEqual(self.run_with([self.ok("x\n", 3)], check=False)[0], "x\n")
        with self.assertRaisesRegex(glkvm.Fail, "ssh: exit 255"):
            self.run_with([("", 255)])


class Jobs(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.patches = [mock.patch.object(glkvm, "JOBS", self.dir.name), mock.patch.object(glkvm, "log")]
        for p in self.patches:
            p.start()
        self.t = glkvm.Target("kvm5", "kvm5.example")

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.dir.cleanup()

    def other(self, input):
        with open(os.path.join(self.dir.name, f"kvm5.{os.getppid()}.json"), "w") as f:  # a live process, not us
            json.dump({"pid": os.getppid(), "kvm": "kvm5", "what": "boot-menu", "input": input, "since": "now"}, f)

    def test_input_refused(self):
        self.other(input=True)
        with self.assertRaisesRegex(glkvm.Fail, "already has a job sending input"):
            glkvm.Job(self.t, "key --hold 5 AltLeft", "input")
        with glkvm.Job(self.t, "key --hold 5 AltLeft", "input", force=True) as j:
            self.assertTrue(os.path.exists(j.path))
        self.assertFalse(os.path.exists(j.path))

    def test_kinds(self):
        self.other(input=False)
        with glkvm.Job(self.t, "type x", "input") as j:  # another job, but not sending input
            self.assertTrue(j.path)
        self.assertIsNone(glkvm.Job(self.t, "shot", "note").path)
        self.assertIsNone(glkvm.Job(self.t, "info", None).path)
        with glkvm.Job(self.t, "rec 10 x.h264", "job") as j:
            with open(j.path) as f:
                self.assertEqual(json.load(f)["input"], False)
            self.assertEqual([x["what"] for x in glkvm.jobs_live("kvm5")], ["boot-menu"])  # not ourselves

    def test_dead_and_partial_files(self):
        with open(os.path.join(self.dir.name, "kvm5.999999999.json"), "w") as f:
            json.dump({"pid": 999999999, "kvm": "kvm5", "what": "x", "since": "now"}, f)
        with open(os.path.join(self.dir.name, "kvm5.1.json.tmp"), "w") as f:
            f.write("{")  # mid-write: skipped, not deleted
        self.assertEqual(glkvm.jobs_live(), [])
        self.assertEqual(os.listdir(self.dir.name), ["kvm5.1.json.tmp"])


class Poll(unittest.TestCase):
    def test_poll(self):
        n = []
        self.assertEqual(glkvm.poll(lambda: n.append(1) or len(n) >= 3 and "x", 5, every=0.01), "x")
        t0 = time.monotonic()
        self.assertIsNone(glkvm.poll(lambda: 0, 0.05, every=0.01))
        self.assertLess(time.monotonic() - t0, 1)


class Cli(unittest.TestCase):
    def test_parse(self):
        p = glkvm.parser()
        a = p.parse_args(["kvm5", "key", "--repeat-for", "20", "F11"])
        self.assertEqual((a.keys, a.repeat_for, a.job(a)), (["F11"], 20.0, "input"))
        a = p.parse_args(["kvm5", "key", "Enter"])
        self.assertEqual(a.job(a), "note")
        a = p.parse_args(["kvm5", "msd", "attach", "x.img", "--disk", "--rw"])
        self.assertEqual((a.cd, a.rw, a.job), (False, True, "note"))
        a = p.parse_args(["kvm5", "msd", "attach", "x.iso"])
        self.assertIsNone(a.cd)
        a = p.parse_args(["kvm5", "msd"])
        self.assertEqual((a.fn, a.job), (glkvm.cmd_msd_ls, None))
        a = p.parse_args(["kvm5", "msd", "upload", "f.img"])
        self.assertEqual(a.job, "job")
        a = p.parse_args(["kvm5", "ssh", "ls", "-la", "/userdata"])
        self.assertEqual((a.cmd, a.remote), ("ssh", ["ls", "-la", "/userdata"]))
        a = p.parse_args(["kvm5", "mouse", "click", "10", "20", "--size", "1920x1080"])
        self.assertEqual(a.size, (1920, 1080))
        a = p.parse_args(["kvm5", "usb", "order", "storage-first"])
        self.assertEqual(a.job(a), "note")
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            p.parse_args(["kvm5", "key", "--hold", "1", "--repeat-for", "2", "F11"])


if __name__ == "__main__":
    unittest.main()
