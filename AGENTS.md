# AGENTS.md

Notes for coding agents working on ipkvmctl. What the tool does and how to use it is in README.md.

## Rules

- One file, `ipkvmctl.py`, standard library only (PyYAML optional, with the fallback reader kept in step). It must run
  under the system Python (3.9 or newer), from cron and on a fresh machine without a venv. `ffmpeg` and the OpenSSH
  client are the only outside tools.
- No site-specific names, addresses, passwords or paths in the code, tests or docs: those belong in the user's
  config and inventory. Tests use `kvm5`, `desktop` and the `.example` domain.
- Commits: `area: subject` (`msd:`, `ssh:`, `tests:`), with a body saying why.

## Checking a change

1. `python3 -m unittest discover -s tests` (add a test for any pure logic you touch).
2. `ipkvmctl check <kvm>`: every API route and ssh feature, PASS/FAIL.
3. The command you changed, on a real KVM. Test anything that changes state (`msd attach/detach/upload/rm`,
   `usb order`, keys, typing, mouse) only on a KVM whose machine is off or idle, and put its previous state back
   afterwards (attached image, `start_cdrom`/`start_flash`, USB order). Never detach a writable image a machine
   may be running from.

## Fixes that a cleanup could undo

- Dropbear drops a new ssh session's output for about a second after kvmd stops its streamer. Keep the
  begin/end markers in `Ssh.run`, and keep scripts run through it idempotent (or pass `retry=False`).
- The video signal is `hdmi.signal` / `real_resolution != no_signal`; `source.online` stays true with no input.
- The websocket has to answer kvmd's pings, or it is dropped after 10-15 s and the streamer stops.
- ssh uses `HostKeyAlias=<name>` and `StrictHostKeyChecking=yes`, so a missing key fails at once instead of the
  askpass helper answering the host-key prompt and hanging. The password goes through the environment, not a file.
- Each upload takes a free port and its own pid file, and kills a socat only after `/proc/PID/cmdline` shows it
  is that upload's listener; never `pkill socat` (it would kill a parallel upload).
- `usb_order` runs with `retry=False`: each run unbinds the UDC and re-plugs the target's USB.
- `check_name` whitelists image names: they go into root shell commands on the KVM.
- What a command does about other sessions' jobs is the parser's `job=` (class `Job`), not code in the command.
