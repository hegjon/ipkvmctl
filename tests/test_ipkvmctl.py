"""Offline tests: everything that needs no KVM. Run: python3 -m unittest discover -s tests"""
import importlib.util, json, os, socket, subprocess, sys, tempfile, threading, time, unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
# Not the user's own settings: no config file, no IPKVMCTL_* from the environment.
for _key in [k for k in os.environ if k.startswith("IPKVMCTL_")]:
    del os.environ[_key]
os.environ["IPKVMCTL_CONFIG"] = os.devnull
import ipkvmctl  # noqa: E402

ipkvmctl.PASSWORD = "test"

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
          tool: ipkvmctl
        kvm12:
          tool: ipkvmctl
"""


class Inventory(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".yaml")
        with os.fdopen(fd, "w") as f:
            f.write(INV)
        patcher = mock.patch.object(ipkvmctl, "DOMAIN", ".example")
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        os.unlink(self.path)

    def readers(self):
        return [ipkvmctl.read_inventory_flat(self.path)] + ([ipkvmctl.read_inventory(self.path)] if HAVE_YAML else [])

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
            t = ipkvmctl.resolve("desktop", inv)
            self.assertEqual((t.name, t.host, t.machine, t.inv.get("boot_menu")),
                             ("kvm5", "kvm5.example", "desktop", "F11"))
            t = ipkvmctl.resolve("kvm5", inv)
            self.assertEqual((t.host, t.machine), ("kvm5.example", "desktop"))
            self.assertEqual(ipkvmctl.resolve("kvm5.example", inv).name, "kvm5")
            self.assertEqual(ipkvmctl.resolve("192.0.2.10", inv).host, "192.0.2.10")
            t = ipkvmctl.resolve("comet", inv)  # any KVM by its host name, inventory or not
            self.assertEqual((t.name, t.host, t.machine), ("comet", "comet.example", None))
            for arg, msg in [("oldlaptop", "no KVM"), ("spare", "no KVM"), ("nuc", "nanokvm"), ("kvm2", "nanokvm"),
                             ("multi", "port 3"), ("kvm12:3", "no ports"), ("kvm5.example:443", "no ports"),
                             ("fe80::1", "IPv6"), ("no such", "bad target"), ("-x", "bad target")]:
                with self.assertRaisesRegex(ipkvmctl.Fail, msg):
                    ipkvmctl.resolve(arg, inv)

    def test_no_inventory(self):
        self.assertEqual(ipkvmctl.read_inventory(self.path + ".missing"), {})
        with mock.patch.object(ipkvmctl, "DOMAIN", ""):
            self.assertEqual(ipkvmctl.resolve("comet", {}).host, "comet")


class Config(unittest.TestCase):
    def test_file_and_environment(self):
        with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False) as f:
            f.write("# ipkvmctl\nIPKVMCTL_DOMAIN=.example\nexport IPKVMCTL_PASSWORD='s3cret'\nnonsense\n")
        self.addCleanup(os.unlink, f.name)
        conf = ipkvmctl.read_config(f.name)
        self.assertEqual(conf, {"IPKVMCTL_DOMAIN": ".example", "IPKVMCTL_PASSWORD": "s3cret"})
        self.assertEqual(ipkvmctl.read_config(f.name + ".missing"), {})
        with mock.patch.dict(os.environ, {"IPKVMCTL_DOMAIN": ".other"}):
            self.assertEqual(ipkvmctl.setting(conf, "IPKVMCTL_DOMAIN"), ".other")
        with mock.patch.dict(os.environ, {"IPKVMCTL_DOMAIN": ""}):
            self.assertEqual(ipkvmctl.setting(conf, "IPKVMCTL_DOMAIN"), ".example")
        self.assertEqual(ipkvmctl.setting(conf, "IPKVMCTL_INVENTORY", "x"), "x")

    def test_password(self):
        with mock.patch.object(ipkvmctl, "PASSWORD", ""), mock.patch.object(ipkvmctl.sys.stdin, "isatty", lambda: False):
            with self.assertRaisesRegex(ipkvmctl.Fail, "IPKVMCTL_PASSWORD"):
                ipkvmctl.password()
        with mock.patch.object(ipkvmctl, "PASSWORD", "pw"):
            self.assertEqual(ipkvmctl.password(), "pw")


class Keys(unittest.TestCase):
    def test_chars(self):
        self.assertEqual(ipkvmctl.char_keys("a"), ["KeyA"])
        self.assertEqual(ipkvmctl.char_keys("A"), ["ShiftLeft", "KeyA"])
        self.assertEqual(ipkvmctl.char_keys("7"), ["Digit7"])
        self.assertEqual(ipkvmctl.char_keys("\n"), ["Enter"])
        self.assertEqual(ipkvmctl.char_keys("|"), ["ShiftLeft", "Backslash"])
        for bad in ("é", "ä", "€", "٣"):
            with self.assertRaises(ipkvmctl.Fail):
                ipkvmctl.char_keys(bad)

    def test_unescape(self):
        self.assertEqual(ipkvmctl.unescape("a\\nb\\tc\\\\d é"), "a\nb\tc\\d é")
        for bad in ("\\x41", "\\r"):
            with self.assertRaises(ipkvmctl.Fail):
                ipkvmctl.unescape(bad)

    def test_names(self):
        self.assertEqual(ipkvmctl.combo("ControlLeft+AltLeft+F2"), ["ControlLeft", "AltLeft", "F2"])
        self.assertEqual(ipkvmctl.combo("ctrl+alt+f2"), ["ControlLeft", "AltLeft", "F2"])
        self.assertEqual(ipkvmctl.combo("esc"), ["Escape"])
        self.assertEqual(ipkvmctl.combo("a"), ["KeyA"])
        self.assertEqual(ipkvmctl.combo("1"), ["Digit1"])
        for bad in ("not a key", "٣", "²", "Kéy"):
            with self.assertRaises(ipkvmctl.Fail):
                ipkvmctl.combo(bad)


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
            b0, got = self.unmask(ipkvmctl.frame(p))
            self.assertEqual((b0, got), (0x82, p))
        self.assertEqual(ipkvmctl.frame(b"", op=0xA)[0], 0x8A)

    def test_reader_answers_pings(self):
        """kvmd drops a client that does not answer its pings, and the video streamer with it."""
        ours, kvmd = socket.socketpair()
        ws = ipkvmctl.WS.__new__(ipkvmctl.WS)
        ws.api, ws.s, ws.rest, ws.lock, ws.alive = ipkvmctl.Api(ipkvmctl.Target("kvm5", "kvm5.example")), ours, b"", \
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
        with self.assertRaisesRegex(ipkvmctl.Fail, "closed the websocket"):
            ws.key("KeyA", True)
        ours.close()
        kvmd.close()


class Mouse(unittest.TestCase):
    def test_axis(self):
        self.assertEqual(ipkvmctl.axis("0", 1920), -32768)
        self.assertEqual(ipkvmctl.axis("1919", 1920), 32767)
        self.assertEqual(ipkvmctl.axis("5000", 1920), 32767)
        self.assertEqual(ipkvmctl.axis("50%", 1), 0)
        self.assertEqual(ipkvmctl.axis("100%", 1), 32767)
        self.assertEqual(ipkvmctl.axis("50%", 1920), ipkvmctl.axis("50%", 1))  # percent needs no screen size

    def test_size(self):
        self.assertEqual(ipkvmctl.size_arg("1920x1080"), (1920, 1080))
        with self.assertRaises(Exception):
            ipkvmctl.size_arg("1920")


class FakeApi(ipkvmctl.Api):
    def __init__(self, answers):
        super().__init__(ipkvmctl.Target("kvm5", "kvm5.example"))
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
        api = FakeApi({"streamer": ipkvmctl.Fail("refused")})
        self.assertIsNone(api.source())
        self.assertEqual(str(api.error), "refused")


class MsdState(unittest.TestCase):
    MSD = {"drive": {"connected": True, "cdrom": False, "rw": True, "image": {"name": "pi.img"}},
           "storage": {"images": {"pi.img": {"size": 10}, "x.iso": {"size": 20}},
                       "parts": {"": {"free": 5, "size": 50}}}}

    def test_snapshot(self):
        m = ipkvmctl.Msd(FakeApi({"msd": self.MSD}))
        self.assertEqual((m.attached, m.selected, m.free, m.size, sorted(m.images)),
                         ("pi.img", "pi.img", 5, 50, ["pi.img", "x.iso"]))
        self.assertEqual(m.kind(), "disk, writable")
        m = ipkvmctl.Msd(FakeApi({"msd": dict(self.MSD, drive=dict(self.MSD["drive"], connected=False))}))
        self.assertEqual((m.attached, m.selected), (None, "pi.img"))
        m = ipkvmctl.Msd(FakeApi({"msd": {}}))
        self.assertEqual((m.attached, m.images, m.free), (None, {}, 0))

    def test_names(self):
        for ok in ("distro-3f59a9d4-edge.iso", "k17_pi5.img", "a+b.iso", "1.iso"):
            ipkvmctl.check_name(ok)
        for bad in ("", "x;reboot", "a(1).iso", "a,b.iso", "*.iso", "a b.iso", ".hidden", "-rf", "a/b", "x\n"):
            with self.assertRaises(ipkvmctl.Fail, msg=bad):
                ipkvmctl.check_name(bad)


class SshRun(unittest.TestCase):
    """The Comet's Dropbear loses a session's output for a second after the streamer stops: the markers catch it."""

    def run_with(self, outputs, **kw):
        calls = []

        def fake(argv, **_):
            calls.append(argv)
            out, rc = outputs[len(calls) - 1]
            return subprocess.CompletedProcess(argv, rc, out, "")
        with ipkvmctl.Ssh(ipkvmctl.Target("kvm5", "kvm5.example")) as s, mock.patch.object(ipkvmctl.subprocess, "run", fake), \
                mock.patch.object(ipkvmctl.time, "sleep"):
            return s.run("echo hi", **kw), len(calls)

    def ok(self, body, rc=0):
        return f"{ipkvmctl.Ssh.BEGIN}\n{body}{ipkvmctl.Ssh.END}{rc}\n", 0

    def test_markers(self):
        self.assertEqual(self.run_with([self.ok("hi\n")]), ("hi\n", 1))

    def test_dropped_output_is_retried(self):
        self.assertEqual(self.run_with([("", 0), ("hi\n", 0), self.ok("hi\n")]), ("hi\n", 3))

    def test_dropped_output_without_retry(self):
        with self.assertRaises(ipkvmctl.Dropped):
            self.run_with([("", 0)], retry=False)

    def test_exit_status(self):
        with self.assertRaisesRegex(ipkvmctl.Fail, "exit 3"):
            self.run_with([self.ok("oops\n", 3)])
        self.assertEqual(self.run_with([self.ok("x\n", 3)], check=False)[0], "x\n")
        with self.assertRaisesRegex(ipkvmctl.Fail, "ssh: exit 255"):
            self.run_with([("", 255)])


class Jobs(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.patches = [mock.patch.object(ipkvmctl, "JOBS", self.dir.name), mock.patch.object(ipkvmctl, "log")]
        for p in self.patches:
            p.start()
        self.t = ipkvmctl.Target("kvm5", "kvm5.example")

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.dir.cleanup()

    def other(self, input):
        with open(os.path.join(self.dir.name, f"kvm5.{os.getppid()}.json"), "w") as f:  # a live process, not us
            json.dump({"pid": os.getppid(), "kvm": "kvm5", "what": "boot-menu", "input": input, "since": "now"}, f)

    def test_input_refused(self):
        self.other(input=True)
        with self.assertRaisesRegex(ipkvmctl.Fail, "already has a job sending input"):
            ipkvmctl.Job(self.t, "key --hold 5 AltLeft", "input")
        with ipkvmctl.Job(self.t, "key --hold 5 AltLeft", "input", force=True) as j:
            self.assertTrue(os.path.exists(j.path))
        self.assertFalse(os.path.exists(j.path))

    def test_kinds(self):
        self.other(input=False)
        with ipkvmctl.Job(self.t, "type x", "input") as j:  # another job, but not sending input
            self.assertTrue(j.path)
        self.assertIsNone(ipkvmctl.Job(self.t, "shot", "note").path)
        self.assertIsNone(ipkvmctl.Job(self.t, "info", None).path)
        with ipkvmctl.Job(self.t, "rec 10 x.h264", "job") as j:
            with open(j.path) as f:
                self.assertEqual(json.load(f)["input"], False)
            self.assertEqual([x["what"] for x in ipkvmctl.jobs_live("kvm5")], ["boot-menu"])  # not ourselves

    def test_dead_and_partial_files(self):
        with open(os.path.join(self.dir.name, "kvm5.999999999.json"), "w") as f:
            json.dump({"pid": 999999999, "kvm": "kvm5", "what": "x", "since": "now"}, f)
        with open(os.path.join(self.dir.name, "kvm5.1.json.tmp"), "w") as f:
            f.write("{")  # mid-write: skipped, not deleted
        self.assertEqual(ipkvmctl.jobs_live(), [])
        self.assertEqual(os.listdir(self.dir.name), ["kvm5.1.json.tmp"])


class Poll(unittest.TestCase):
    def test_poll(self):
        n = []
        self.assertEqual(ipkvmctl.poll(lambda: n.append(1) or len(n) >= 3 and "x", 5, every=0.01), "x")
        t0 = time.monotonic()
        self.assertIsNone(ipkvmctl.poll(lambda: 0, 0.05, every=0.01))
        self.assertLess(time.monotonic() - t0, 1)


class Cli(unittest.TestCase):
    def test_parse(self):
        p = ipkvmctl.parser()
        a = p.parse_args(["key", "kvm5", "--repeat-for", "20", "F11"])
        self.assertEqual((a.keys, a.repeat_for, a.job(a)), (["F11"], 20.0, "input"))
        a = p.parse_args(["key", "kvm5", "Enter"])
        self.assertEqual(a.job(a), "note")
        a = p.parse_args(["msd", "kvm5", "attach", "x.img", "--disk", "--rw"])
        self.assertEqual((a.cd, a.rw, a.job), (False, True, "note"))
        a = p.parse_args(["msd", "kvm5", "attach", "x.iso"])
        self.assertIsNone(a.cd)
        a = p.parse_args(["msd", "kvm5"])
        self.assertEqual((a.fn, a.job), (ipkvmctl.cmd_msd_ls, None))
        a = p.parse_args(["msd", "kvm5", "upload", "f.img"])
        self.assertEqual(a.job, "job")
        a = p.parse_args(["ssh", "kvm5", "ls", "-la", "/userdata"])
        self.assertEqual((a.cmd, a.remote), ("ssh", ["ls", "-la", "/userdata"]))
        a = p.parse_args(["mouse", "kvm5", "click", "10", "20", "--size", "1920x1080"])
        self.assertEqual(a.size, (1920, 1080))
        a = p.parse_args(["usb", "kvm5", "order", "storage-first"])
        self.assertEqual(a.job(a), "note")
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            p.parse_args(["key", "kvm5", "--hold", "1", "--repeat-for", "2", "F11"])
        a = p.parse_args(["jobs"])
        self.assertEqual(a.cmd, "jobs")
        a = p.parse_args(["msd", "kvm5", "attach", "x.iso"])
        self.assertEqual((a.target, a.name), ("kvm5", "x.iso"))

    def test_old_order(self):
        with mock.patch("sys.stderr") as err:
            self.assertEqual(ipkvmctl.reorder(["kvm5", "msd", "ls"]), ["msd", "kvm5", "ls"])
            self.assertIn("command comes first", "".join(c.args[0] for c in err.write.call_args_list))
        for argv in (["msd", "kvm5", "ls"], ["ssh", "kvm5", "info"], ["jobs"], ["--help"], [], ["kvm5", "jobs"]):
            self.assertEqual(ipkvmctl.reorder(list(argv)), argv)


if __name__ == "__main__":
    unittest.main()
