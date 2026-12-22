# ipkvmctl

A command-line tool for KVMs over IP: screenshots, keys and typing, the mouse, virtual media, recording, and
waiting for the target's video signal.

Supported today: GL.iNet Comet (GL-RM1, GL-RM1PE). The Comet runs GL.iNet's fork of PiKVM's kvmd; ipkvmctl talks to
its HTTPS API and websocket, and over ssh (root, Dropbear) for the parts the API doesn't cover. Other kvmd-based
KVMs (PiKVM and its kin) may work but are untested; KVMs with other APIs could become further backends. Built for
unattended use: installs and tests driven by scripts and cron, where a KVM is the target machine's only screen and
keyboard.

One Python file, standard library only (PyYAML is used when present, not needed). `shot` needs `ffmpeg`; ssh
features need an OpenSSH client. Linux and macOS.

## Install

```
uv tool install git+https://github.com/hegjon/ipkvmctl     # or: pipx install git+https://github.com/hegjon/ipkvmctl
```

Or put the file on your PATH: it runs under any Python 3.9 or newer.

```
curl -o ~/.local/bin/ipkvmctl https://raw.githubusercontent.com/hegjon/ipkvmctl/master/ipkvmctl.py && chmod +x ~/.local/bin/ipkvmctl
```

## Setup

ipkvmctl its reads settings from the environment, or from `~/.config/ipkvmctl/config` (`KEY=value` lines; the
environment wins; `IPKVMCTL_CONFIG` names another file):

```
IPKVMCTL_PASSWORD=...          # the KVM's admin password (kvmd and root ssh); asked for on a terminal when unset
IPKVMCTL_DOMAIN=.example.lan   # appended to a target without a dot: `ipkvmctl info kvm1` -> kvm1.example.lan
IPKVMCTL_INVENTORY=~/kvms.yaml # optional; default ~/.config/ipkvmctl/inventory.yaml
```

Keep the file private (`chmod 600`) when it holds the password. With kvmd's login turned off, the API needs no
password; ssh always does.

ssh checks the KVM's host key under its short name, strictly. Add it once:

```
ssh-keyscan kvm1.example.lan | sed 's/^[^ ]*/kvm1/' >> ~/.ssh/known_hosts
```

## Targets

`ipkvmctl COMMAND TARGET`, where TARGET is a KVM's host name (`kvm1`, `kvm1.example.lan`) or address, or a machine
named in the inventory. The inventory says which KVM each machine is on, so you can write `ipkvmctl shot desktop`
and `boot-menu` knows that machine's boot-menu key. It is an Ansible-style YAML file; ipkvmctl reads every host's
fields and ignores the grouping:

```yaml
all:
  children:
    machines:
      hosts:
        desktop:
          kvm: kvm1          # the KVM this machine is on
          boot_menu: F11     # its firmware's boot-menu key, for `boot-menu`
        laptop:
          kvm: kvm2
    kvms:
      hosts:
        kvm1:
          model: GL.iNet Comet (GL-RM1)
        kvm3:
          model: Sipeed NanoKVM
          tool: nanokvm      # any tool other than ipkvmctl or kvmd: ipkvmctl refuses this KVM
```

Without PyYAML a small built-in reader handles files of this shape (nested `key: value` maps, no lists or flow
style).

## Commands

```
ipkvmctl info desktop                      firmware, USB configured?, HDMI signal, attached media, gadget
ipkvmctl check kvm1                        PASS/FAIL for every API route and ssh feature used; rerun after firmware updates
ipkvmctl shot desktop [out.png]            screenshot; presses Shift to wake a sleeping display (--no-wake)
ipkvmctl key desktop ctrl+alt+F2 Enter     KeyboardEvent.code names, + for chords; esc/ctrl/alt/f12/a/1 accepted
ipkvmctl key desktop --repeat-for 20 F11   tap through a firmware window; --hold 10 AltLeft keeps it down
ipkvmctl type desktop 'a\n'                US-layout ASCII, \n \t \\ escapes; `type -` reads stdin as is
ipkvmctl mouse desktop click 50% 50%       percent (needs no picture) or capture pixels; --button right, --double; scroll -3
ipkvmctl boot-menu desktop --after-nosignal   wait for the reboot's signal drop, then tap the inventory's boot_menu key
ipkvmctl rec kvm1 600 boot.h264 --index    raw H.264 for N s, reopened across signal drops; .idx = arrival times
ipkvmctl wait kvm1 nosignal --timeout 900  block until the HDMI signal goes (or `signal` comes back)
ipkvmctl msd kvm1                          images, sizes, which one is attached, free space
ipkvmctl msd kvm1 upload big.iso           socat over TCP (~60-100 MB/s); --http uses kvmd's write (~25 MB/s); --verify
ipkvmctl msd kvm1 attach big.iso           .iso attaches as CD-ROM; others as a USB disk (--disk/--cd, --rw)
ipkvmctl msd kvm1 attach pi.img --disk --rw --storage-first   disk for U-Boot / a Pi: flash drive off, storage = interface 0
ipkvmctl msd kvm1 detach [NAME]            NAME required when the drive is writable (an OS may run from it)
ipkvmctl msd kvm1 rm NAME
ipkvmctl usb kvm1                          UDC state (configured / not attached / default), interface order, LUN files
ipkvmctl usb kvm1 order storage-first|kvmd
ipkvmctl ssh kvm1 [CMD...]
ipkvmctl jobs                              ipkvmctl jobs on this computer: wait, rec, msd upload, and input jobs
```

`ipkvmctl COMMAND --help` has the details. Every error ends as one `ipkvmctl: ...` line and exit status 1.

The old order, `ipkvmctl TARGET COMMAND`, still works and prints the new form on stderr.

## What it does for you

- **Video needs a client.** kvmd runs the streamer only while someone holds `/api/ws`. Every command that reads
  video opens its own websocket and answers kvmd's pings (a client that doesn't is dropped after 10-15 s), so
  `wait` doesn't mistake "no client" for "no signal" and a `rec` can run for an hour.
- **Signal is `hdmi.signal`, not `source.online`.** The source reports online with no HDMI input at all
  (`real_resolution: no_signal`).
- **Attaching a disk image** sets `start_cdrom=true, start_flash=false` first: kvmd's image goes in
  `mass_storage.0` ("Optical Drive" even with `cdrom=0`), and GL.iNet's empty File Sharing "Flash Drive" would
  otherwise be the first disk a bootloader finds. It waits for the gadget to finish re-applying.
- **U-Boot probes only interface 0**; kvmd links the HID functions first. `--storage-first` / `usb order` relinks
  them (kvmd puts its own order back on any later `otg_functions` change, and U-Boot then has no keyboard).
- **Safety rails**: attaching over an attached image, detaching a writable image without naming it, removing or
  overwriting an attached image all refuse without `--force` / the name. Input jobs (`type`, `boot-menu`, `key
  --hold`/`--repeat-for`) refuse to start while another one drives the same KVM from this computer (`--force`);
  other commands that change something list the jobs they would cross. `boot-menu --after-nosignal` sends no keys
  when the signal never drops. Image names are plain file names (letters, digits, `. _ + -`): they reach root
  shell commands on the KVM.
- **ssh**: the host key is checked under the KVM's own name (`HostKeyAlias`) and strictly, so a missing key fails
  at once instead of the askpass helper answering the host-key prompt and hanging. The password reaches the
  askpass helper through the environment, never a file.
- **Dropbear loses output after a streamer stop.** For about a second after kvmd stops its streamer (any client
  leaving), a new ssh session's output is dropped although its commands run. Every ssh call wraps its output in
  markers; idempotent ones are retried, others fail loudly.
- **Uploads** take a free port and their own pid file, kill a socat only after `/proc` shows it is still theirs
  (so parallel uploads don't kill each other), check free space first, and wait until kvmd lists the file at its
  full size. A failed or interrupted upload (Ctrl-C, SIGTERM) stops its socat and removes the partial image. The
  socat upload is plain TCP, unencrypted: use `--http` on networks you don't trust.
- **Reconnects**: `wait`, `rec` and `boot-menu --after-nosignal` reconnect when kvmd drops the websocket, and take
  a minute without kvmd's pings as a dropped connection.

Comet certificates are self-signed, so ipkvmctl doesn't verify the KVM's TLS certificate.

## Not done yet

- Comet X (GL-RM4PE) port switching: `kvm:` values like `kvm1:3` are refused. kvmd's API has it:
  `POST /api/switch/set_active?port=<0-based>`; `GET /api/switch` -> `.result.summary` (`active_port`,
  `active_id` "1.<1-based>"). Video, keyboard and shots follow the active port, so take a `shot` before typing.
- ATX power (`/api/atx`): untested, no ATX board at hand.
- Keyboard layouts other than US for `type`.

Tested with Comet firmware V1.10.x (kvmd 4.82). `ipkvmctl check KVM` tells you whether yours behaves the same.

## Tests

`python3 -m unittest discover -s tests` covers everything that needs no KVM: both inventory readers (and that
they agree, when PyYAML is installed), config and targets, key names and image names, websocket framing and ping
answers, the signal rule, the virtual-media snapshot, ssh's output markers and retry, the jobs rules and argument
parsing. `ipkvmctl check KVM` is the live test.

## License

MIT, see [LICENSE](LICENSE).
