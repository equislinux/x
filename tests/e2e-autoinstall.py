#!/usr/bin/env python3
"""End-to-end autoinstall test for the X live ISO (local only, no CI).

Automates the full unattended path in QEMU:

  1. Boots the live ISO (BIOS/syslinux or UEFI/GRUB) and selects the
     "autoinstall" menu entry by sending its hotkey ('a') through the QEMU
     monitor.
  2. Attaches a seed disk labeled `cidata` with x-install.json, so
     x-autoinstall.service runs the text installer.
  3. Waits on the serial console for `installation complete` and a zero
     installer exit code; fails on known error markers.
  4. Powers the guest off cleanly via ACPI.
  5. Boots the installed disk, logs in on the serial console (ttyS0) and
     asserts `xgen status` (running = install generation, default = the
     first-boot generation) and `xgen verify` (live system matches the
     first-boot generation).

Everything is local: this is the repeatable harness for the VM validation
door. It needs no GitHub Actions and no root on the host (QEMU/KVM only).

Requires: qemu-system-x86_64, qemu-img, python3, mkfs.vfat + mcopy (dosfstools,
mtools); for --mode uefi the OVMF 4m firmware (edk2-ovmf).

Usage:
    ./tests/e2e-autoinstall.py --mode uefi
    ./tests/e2e-autoinstall.py --mode bios --profile core --encryption no
    ./tests/e2e-autoinstall.py --mode uefi --backend xpm --profile core
    ./tests/e2e-autoinstall.py --mode uefi --iso out/x-2026.10.03-x86_64.iso
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

SELF_DIR = Path(__file__).resolve().parent
X_DIR = SELF_DIR.parent
WORKSPACE = X_DIR.parent

OVMF_CODE = Path("/usr/share/edk2/x64/OVMF_CODE.4m.fd")
OVMF_VARS = Path("/usr/share/edk2/x64/OVMF_VARS.4m.fd")

INSTALL_GENERATION = "0001"
FIRST_BOOT_GENERATION = "0002"


class E2EError(RuntimeError):
    pass


class E2EExpectTimeout(E2EError):
    pass


def log(msg: str) -> None:
    print(f"[e2e] {msg}", flush=True)


class Console:
    """Serial console over a QEMU unix chardev (we connect, QEMU listens)."""

    def __init__(self, sock_path: Path, log_path: Path) -> None:
        self.sock_path = sock_path
        self.log = open(log_path, "wb")
        self.text = ""
        self.cursor = 0
        self.sock: socket.socket | None = None

    def connect(self, timeout: float = 20.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.connect(str(self.sock_path))
                s.settimeout(0.25)
                self.sock = s
                return
            except OSError:
                time.sleep(0.1)
        raise E2EError(f"serial console {self.sock_path} did not accept a connection")

    def pump(self, duration: float) -> None:
        assert self.sock is not None
        end = time.time() + duration
        while True:
            remain = end - time.time()
            if remain <= 0:
                return
            self.sock.settimeout(min(0.25, remain))
            try:
                data = self.sock.recv(4096)
            except socket.timeout:
                continue
            if not data:
                return
            self.log.write(data)
            self.log.flush()
            self.text += data.decode("utf-8", "replace")

    def expect(
        self,
        pattern: str,
        timeout: float,
        *,
        fails: list[str] | None = None,
        start: int | None = None,
    ) -> tuple[re.Match[str], str]:
        rx = re.compile(pattern)
        frx = [re.compile(p) for p in (fails or [])]
        pos = self.cursor if start is None else start
        deadline = time.time() + timeout
        while True:
            m = rx.search(self.text, pos)
            if m:
                self.cursor = m.end()
                return m, self.text[pos : m.end()]
            if frx:
                for f in frx:
                    fm = f.search(self.text, pos)
                    if fm:
                        raise E2EError(
                            f"failure marker {f.pattern!r} found:\n{self.tail()}"
                        )
            if time.time() >= deadline:
                raise E2EExpectTimeout(
                    f"timeout waiting for {pattern!r} after {timeout:.0f}s\n{self.tail()}"
                )
            self.pump(0.3)

    def expect_opt(self, pattern: str, timeout: float) -> bool:
        try:
            self.expect(pattern, timeout)
            return True
        except E2EExpectTimeout:
            return False

    def send(self, data: str) -> None:
        assert self.sock is not None
        self.sock.sendall(data.encode())

    def tail(self, n: int = 3000) -> str:
        return self.text[-n:]

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.log.close()


class Monitor:
    """QEMU HMP monitor over a unix socket."""

    def __init__(self, sock_path: Path) -> None:
        self.sock_path = sock_path
        self.sock: socket.socket | None = None

    def connect(self, timeout: float = 20.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.connect(str(self.sock_path))
                s.settimeout(0.25)
                self.sock = s
                time.sleep(0.1)
                try:
                    s.recv(4096)
                except OSError:
                    pass
                return
            except OSError:
                time.sleep(0.1)
        raise E2EError(f"monitor {self.sock_path} did not accept a connection")

    def cmd(self, line: str) -> None:
        assert self.sock is not None
        self.sock.sendall((line + "\n").encode())

    def sendkey(self, key: str) -> None:
        self.cmd(f"sendkey {key}")

    def powerdown(self) -> None:
        self.cmd("system_powerdown")

    def quit(self) -> None:
        self.cmd("quit")

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass


class E2E:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.workdir = Path(args.workdir).resolve()
        self.disk = self.workdir / "disk.qcow2"
        self.vars = self.workdir / "OVMF_VARS.fd"
        self.seed = self.workdir / "cidata.img"
        self.console: Console | None = None
        self.monitor: Monitor | None = None
        self.proc: subprocess.Popen[bytes] | None = None

    # --- preparation -----------------------------------------------------
    def which(self, *tools: str) -> None:
        missing = [t for t in tools if shutil.which(t) is None]
        if missing:
            raise E2EError(f"missing required tools: {', '.join(missing)}")

    def prepare(self) -> None:
        for tool in ("qemu-system-x86_64", "qemu-img", "mkfs.vfat", "mcopy"):
            self.which(tool)
        if not self.args.iso.is_file():
            raise E2EError(f"ISO not found: {self.args.iso}")
        if self.args.mode == "uefi":
            for f in (OVMF_CODE, OVMF_VARS):
                if not f.is_file():
                    raise E2EError(f"OVMF firmware not found: {f}")

        self.workdir.mkdir(parents=True, exist_ok=True)
        for stale in ("serial.sock", "monitor.sock"):
            (self.workdir / stale).unlink(missing_ok=True)
        for stale in ("serial.log", "qemu.log"):
            (self.workdir / stale).unlink(missing_ok=True)

        log(f"ISO     {self.args.iso}")
        log(f"workdir {self.workdir}")

        if self.args.skip_install:
            if not self.disk.exists():
                raise E2EError(f"--skip-install: no installed disk in {self.workdir}")
            log("reusing the installed disk (--skip-install)")
            return

        self.disk.unlink(missing_ok=True)
        subprocess.run(
            ["qemu-img", "create", "-f", "qcow2", str(self.disk), self.args.disk_size],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        seed_json = self.workdir / "x-install.json"
        seed_env = self.workdir / "x-install.env"
        luks = f',"luks_password":"{self.args.password}"' if self.args.encryption == "yes" else ""
        desktop = self.args.desktop
        hypr = "online" if desktop == "hyprland" else "no"
        agents = "yes" if self.args.agents else "no"
        virt = "yes" if self.args.virt else "no"
        seed_json.write_text(
            "{"
            f'"disk":"/dev/vda","hostname":"{self.args.hostname}",'
            f'"username":"{self.args.user}","password":"{self.args.password}",'
            f'"profile":"{self.args.profile}","bootloader":"{self.args.bootloader}",'
            f'"esp_size":"{self.args.esp_size}","kernel":"{self.args.kernel}",'
            f'"nvidia":"{self.args.nvidia}",'
            f'"encryption":"{self.args.encryption}","hyprland":"{hypr}",'
            f'"desktop":"{desktop}","agents":"{agents}","virtualization":"{virt}",'
            f'"backend":"{self.args.backend}"{luks},'
            '"kernel_params":"console=ttyS0"'
            "}\n"
        )
        env_lines = [f"X_INSTALL_BACKEND={self.args.backend}"]
        if self.args.xpm_repo:
            env_lines.append(f"X_XPM_X_REPO={self.args.xpm_repo}")
        seed_env.write_text("\n".join(env_lines) + "\n")
        subprocess.run(
            ["qemu-img", "create", "-f", "raw", str(self.seed), "64M"],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        subprocess.run(["mkfs.vfat", "-n", "cidata", str(self.seed)], check=True, stdout=subprocess.DEVNULL)
        subprocess.run(
            ["mcopy", "-i", str(self.seed), str(seed_json), "::x-install.json"],
            check=True,
        )
        subprocess.run(
            ["mcopy", "-i", str(self.seed), str(seed_env), "::x-install.env"],
            check=True,
        )
        log(f"backend {self.args.backend}")
        if self.args.mode == "uefi":
            shutil.copyfile(OVMF_VARS, self.vars)

    # --- QEMU ------------------------------------------------------------
    def qemu_cmd(self, boot: str) -> list[str]:
        accel: list[str] = ["-enable-kvm", "-cpu", "host"] if self.args.kvm else []
        fw: list[str] = []
        if self.args.mode == "uefi":
            fw = [
                "-drive", f"file={OVMF_CODE},if=pflash,format=raw,readonly=on",
                "-drive", f"file={self.vars},if=pflash,format=raw",
            ]
        cmd = [
            "qemu-system-x86_64",
            *accel,
            "-m", str(self.args.ram),
            "-smp", str(self.args.cpus),
            *fw,
        ]
        if boot == "iso":
            cmd += [
                "-cdrom", str(self.args.iso),
                "-drive", f"file={self.disk},if=virtio,format=qcow2",
                "-drive", f"file={self.seed},format=raw,if=virtio",
                "-boot", "order=d,menu=on",
            ]
        else:
            cmd += [
                "-drive", f"file={self.disk},if=virtio,format=qcow2",
                "-boot", "order=c,menu=on",
            ]
        cmd += [
            "-netdev", "user,id=net0",
            "-device", "virtio-net-pci,netdev=net0",
            "-display", "none",
            "-serial", f"unix:{self.workdir / 'serial.sock'},server=on,wait=on",
            "-monitor", f"unix:{self.workdir / 'monitor.sock'},server=on,wait=off",
        ]
        return cmd

    def start_qemu(self, boot: str) -> None:
        qlog = open(self.workdir / "qemu.log", "ab")
        self.proc = subprocess.Popen(self.qemu_cmd(boot), stdout=qlog, stderr=subprocess.STDOUT)
        self.console = Console(self.workdir / "serial.sock", self.workdir / "serial.log")
        self.console.connect()
        self.monitor = Monitor(self.workdir / "monitor.sock")
        self.monitor.connect()

    def stop_qemu(self, timeout: float = 150.0) -> None:
        assert self.proc is not None and self.monitor is not None and self.console is not None
        if self.proc.poll() is not None:
            return
        log("ACPI powerdown")
        self.monitor.powerdown()
        deadline = time.time() + timeout
        while self.proc.poll() is None and time.time() < deadline:
            self.console.pump(0.5)
        if self.proc.poll() is None:
            log("guest did not power off; quitting QEMU")
            self.monitor.quit()
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()

    def cleanup(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            if self.monitor is not None:
                self.monitor.quit()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        for obj in (self.console, self.monitor):
            if obj is not None:
                obj.close()

    # --- phases ----------------------------------------------------------
    FAILS = [
        r"autoinstall: no xauto=1; skipping",
        r"installer: no network after 120s; aborting",
        r"warning: the first generation could not be created",
        r"installer: x CLI not found in the target",
        r"autoinstall: install\.sh rc=(?!0)\d+",
    ]

    def select_autoinstall_entry(self) -> None:
        """Send the menu hotkey until the kernel starts booting."""
        assert self.console is not None and self.monitor is not None
        deadline = time.time() + 45
        while time.time() < deadline:
            self.monitor.sendkey(self.args.boot_menu_key)
            self.console.pump(1.0)
            # OVMF also mirrors its own messages to the serial port, so only
            # kernel/initramfs output proves the entry actually booted (the
            # non-autoinstall entries have no console=ttyS0).
            if re.search(
                r"Linux version|running early hook|systemd-udevd|autoinstall:",
                self.console.text,
            ):
                return
        raise E2EError("the autoinstall boot entry never booted (hotkey 'a' lost)")

    def phase_install(self) -> None:
        log("phase 1/2: boot the ISO and run the unattended install")
        self.start_qemu("iso")
        self.select_autoinstall_entry()
        assert self.console is not None
        self.console.expect(r"autoinstall: unattended install from", 240, fails=self.FAILS)
        log("installer running (this takes a while)")
        # The log is echoed at the end; accept either marker as completion and
        # then require the explicit rc=0 line.
        self.console.expect(
            r"installation complete|autoinstall: install\.sh rc=0",
            self.args.timeout,
            fails=self.FAILS,
        )
        self.console.expect(r"autoinstall: install\.sh rc=0", 180, fails=self.FAILS)
        if self.args.backend == "xpm" and "install backend: xpm" not in self.console.text:
            raise E2EError("the installer did not select the xpm backend")
        self.console.pump(3)
        self.stop_qemu()
        # Keep the live-phase serial: phase 2 reuses serial.log.
        try:
            shutil.copy(self.workdir / "serial.log", self.workdir / "serial-phase1.log")
        except OSError:
            pass
        log("phase 1 OK: unattended install finished with rc=0")

    def expect_ok(self, check: str, timeout: float = 90) -> None:
        """Run a shell check as the user and assert it succeeds."""
        assert self.console is not None
        self.console.send(f'{{ {check}; }} && echo E2E_CHK" "_OK || echo E2E_CHK" "_FAIL\n')
        _, seg = self.console.expect(r"E2E_CHK _(?:OK|FAIL)", timeout)
        if "E2E_CHK _FAIL" in seg:
            raise E2EError(f"check failed: {check}\n{seg[-800:]}")

    def _installed_names_cmd(self) -> str:
        """The local package query for the selected backend."""
        if self.args.backend == "xpm":
            return "xpm query | awk '{print $1}'"
        return "pacman -Qq"

    def assert_installed(self, pkg: str) -> None:
        self.expect_ok(f"{self._installed_names_cmd()} | grep -qx {pkg}")

    def assert_installed_any(self, *pkgs: str) -> None:
        pattern = "|".join(re.escape(pkg) for pkg in pkgs)
        self.expect_ok(f"{self._installed_names_cmd()} | grep -Eq '^({pattern})$'")

    def assert_xpm_installed_any(self, *pkgs: str) -> None:
        """AUR payloads are always xpm-managed, including on the pacman backend."""
        pattern = "|".join(re.escape(pkg) for pkg in pkgs)
        self.expect_ok(
            f"xpm query | awk '{{print $1}}' | grep -Eq '^({pattern})$'"
        )

    def assert_not_installed(self, pkg: str) -> None:
        self.expect_ok(f"! ({self._installed_names_cmd()} | grep -qx {pkg})")

    def sudo_expect(self, cmd: str, sentinel: str, timeout: float = 90) -> str:
        """Run a command through sudo on the console, handling the password prompt."""
        assert self.console is not None
        self.console.send(f'sudo {cmd}; echo {sentinel}" "_END\n')
        if self.console.expect_opt(r"[Pp]assword[^\n]*:", 5):
            self.console.send(f"{self.args.password}\n")
        _, seg = self.console.expect(re.escape(sentinel) + r" _END", timeout)
        return seg

    def wait_shell(self, timeout: float = 60) -> None:
        """Wait until the login shell runs commands, without assuming a prompt.

        The created user now logs in with zsh; with starship/equisdots it may
        use a custom prompt glyph, so polling for a sentinel is safer than
        matching `$`, `#` or `%`.
        """
        assert self.console is not None
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.console.send('echo E2E_LOGIN" "_OK\n')
            if self.console.expect_opt(r"E2E_LOGIN _OK", 5):
                return
        raise E2EExpectTimeout(
            f"login shell did not respond after {timeout:.0f}s\n{self.console.tail()}"
        )

    def reboot_and_login(self) -> None:
        """Reboot the guest and log back in on the serial console."""
        assert self.console is not None
        self.console.send("sudo systemctl reboot\n")
        if self.console.expect_opt(r"[Pp]assword[^\n]*:", 5):
            self.console.send(f"{self.args.password}\n")
        if self.args.encryption == "yes":
            self.console.expect(r"[Ee]nter passphrase", self.args.boot_timeout)
            self.console.send(f"{self.args.password}\n")
        self.console.expect(r"login:", self.args.boot_timeout)
        self.console.send(f"{self.args.user}\n")
        self.console.expect(r"[Pp]assword[^\n]*:", 60)
        self.console.send(f"{self.args.password}\n")
        self.wait_shell()
        log("re-login after reboot OK")

    def verify_esp_size(self) -> None:
        """Assert the installed ESP has the requested size."""
        expected = self.args.esp_size * 1024**3
        seg = self.sudo_expect(
            'blockdev --getsize64 "$(findmnt -no SOURCE /boot)"',
            "E2E_ESP_BYTES",
            60,
        )
        # The serial console may prepend OSC/ANSI escapes to the size line.
        matches = [int(value) for value in re.findall(r"\b\d{9,}\b", seg)]
        if not matches:
            raise E2EError(f"could not read the ESP size:\n{seg[-600:]}")
        actual = matches[-1]
        if abs(actual - expected) > 8 * 1024**2:
            raise E2EError(
                f"ESP size is {actual} bytes, expected {expected} "
                f"({self.args.esp_size} GiB):\n{seg[-600:]}"
            )
        log(f"ESP size OK: {actual} bytes ({self.args.esp_size} GiB)")

    def verify_payload(self) -> None:
        """Assert the base tools (and the desktop payload when requested)."""
        user = self.args.user
        log("checking base tools (xfetch/xtop)")
        self.expect_ok("command -v xfetch")
        self.expect_ok("command -v xtop")
        self.assert_xpm_installed_any("xfetch-bin", "xfetch-git", "xfetch-core-bin")
        self.assert_xpm_installed_any("xtop-git", "xtop-bin")
        self.assert_installed("x-scripts")
        if self.args.backend == "xpm":
            log("checking the xpm backend (packages, boot files)")
            self.expect_ok("command -v xpm")
            for pkg in ("base", self.args.kernel, "mkinitcpio", "xpm", "x-scripts"):
                self.assert_installed(pkg)
            self.expect_ok(f"test -f /boot/vmlinuz-{self.args.kernel}")
            self.expect_ok(f"test -f /boot/initramfs-{self.args.kernel}.img")
            self.expect_ok("stat -c '%a %u %g %n' /usr/bin/sudo")
            self.expect_ok(
                f"! grep -qs 'xpm shell integration' /root/.bashrc /root/.zshrc "
                f"/home/{user}/.bashrc /home/{user}/.zshrc"
            )
        if self.args.nvidia == "yes":
            log("checking NVIDIA DKMS payload and boot ordering")
            self.assert_installed_any("nvidia-dkms", "nvidia-open-dkms")
            self.expect_ok("grep -q 'options nvidia_drm modeset=1 fbdev=1' /etc/modprobe.d/nvidia.conf")
            self.expect_ok("grep -q nvidia_drm /etc/mkinitcpio.conf")
            self.expect_ok("systemctl is-enabled x-nvidia-ready.service")
        log("checking the created user's shell (zsh)")
        self.assert_installed("zsh")
        self.expect_ok(f'getent passwd {user} | cut -d: -f7 | grep -qx /usr/bin/zsh')
        self.expect_ok('grep -qx /usr/bin/zsh /etc/shells')
        self.assert_installed(self.args.kernel)
        self.assert_installed(f"{self.args.kernel}-headers")
        self.expect_ok(
            f'test "$(cat /usr/lib/modules/$(uname -r)/pkgbase)" = "{self.args.kernel}"'
        )
        self.expect_ok("command -v xfetch")
        self.expect_ok("command -v xtop")
        self.expect_ok("xfetch --help 2>&1 | grep -q -- --gen-config")
        self.expect_ok("xfetch --gen-config")
        self.expect_ok(f"test -f /home/{user}/.config/xfetch/config.jsonc")
        self.expect_ok("xtop --help 2>&1 | grep -qi plugin")
        if self.args.profile == "full" and self.args.desktop == "hyprland":
            log("checking desktop payload (zsh + kitty shaders)")
            self.expect_ok(f"test -f /home/{user}/.config/kitty/shaders/x-trail.pipeline")
            self.expect_ok(f"grep -q '^custom_shaders' /home/{user}/.config/kitty/kitty.conf")
            self.expect_ok("command -v slangc")
            self.expect_ok(f"test -f /home/{user}/.zshrc")
            self.expect_ok(f"grep -q 'starship init zsh' /home/{user}/.zshrc")
            self.assert_installed("noto-fonts-cjk")
        if self.args.agents:
            log("checking agent payload (opencode + Xscriptor bundle)")
            self.expect_ok("command -v opencode")
            self.expect_ok(f"test -d /home/{user}/.config/opencode/agents")
            self.expect_ok(f"test -d /home/{user}/.config/opencode/skills")
            self.expect_ok(f"test -d /home/{user}/.local/state/x/agents")
        if self.args.desktop == "hyprland":
            log("checking Hyprland/equisdots payload")
            self.assert_installed("hyprland")
            self.expect_ok("command -v Hyprland")
            self.expect_ok(f"test -f /home/{user}/.config/hypr/hyprland.lua")
            self.expect_ok(f"test -f /home/{user}/.config/hypr/settings.json")
            self.expect_ok(f"test -d /home/{user}/.config/hypr/scripts/quickshell")
            self.expect_ok(f"test -x /home/{user}/.local/bin/dots")
            self.assert_installed("quickshell-git")
            self.assert_installed("networkmanager-dmenu-git")
            self.assert_installed("swayosd-git")
            self.assert_installed("bibata-cursor-theme")
            self.assert_installed("mpvpaper")
            self.assert_installed("networkmanager-dmenu-git")
        if self.args.desktop == "niri":
            log("checking niri/equisdots payload")
            self.assert_installed("niri")
            self.expect_ok("command -v niri")
            self.expect_ok(f"test -f /home/{user}/.config/niri/config.kdl")
            self.expect_ok(f"niri validate -c /home/{user}/.config/niri/config.kdl")
            self.expect_ok(f"test -f /home/{user}/.local/bin/dotsniri")
            self.expect_ok("test -f /etc/pam.d/quickshell")
            self.expect_ok("test -f /usr/share/sddm/themes/x/Main.qml")
        if self.args.desktop == "kde":
            log("checking KDE Plasma payload and X branding")
            self.assert_installed("plasma-meta")
            self.assert_installed("x-kde-settings")
            self.expect_ok("test -f /usr/share/plasma/look-and-feel/org.x.desktop/metadata.json")
            self.expect_ok("grep -q 'LookAndFeelPackage=org.x.desktop' /etc/xdg/kdeglobals")
            self.expect_ok("test -f /usr/share/color-schemes/XDark.colors")
            self.expect_ok("test -f /usr/share/sddm/themes/x/Main.qml")
            self.expect_ok("test -f /usr/share/fonts/HackNerdFont/HackNerdFont-Regular.ttf")
            self.expect_ok("fc-match -f '%{file}\n' 'Hack Nerd Font' | grep -q HackNerdFont")
            self.expect_ok("systemctl is-enabled sddm.service")
            self.expect_ok("test -f /usr/share/wayland-sessions/plasma.desktop")
        self.expect_ok("grep -q '^PRETTY_NAME=\"X Linux\"' /etc/os-release")
        if self.args.virt:
            log("checking virtualization stack (QEMU/KVM + libvirt + virt-manager)")
            self.assert_installed("qemu-desktop")
            self.assert_installed("qemu-img")
            self.assert_installed("libvirt")
            self.assert_installed("virt-manager")
            self.expect_ok("command -v virt-manager")
            self.expect_ok(f"id -nG {user} | grep -qw libvirt")
            self.expect_ok(f"id -nG {user} | grep -qw kvm")
            self.expect_ok("systemctl is-enabled libvirtd.socket")
            self.expect_ok("test -L /etc/libvirt/qemu/networks/autostart/default.xml")
            self.expect_ok("virsh -c qemu:///system net-info default | grep -q 'Active:.*yes'")

    def phase_verify(self) -> None:
        log("phase 2/2: boot the installed disk and verify the generation")
        self.start_qemu("disk")
        assert self.console is not None and self.monitor is not None
        if self.args.encryption == "yes":
            # initramfs encrypt hook prompts on /dev/console (serial here).
            self.console.expect(r"[Ee]nter passphrase", self.args.boot_timeout)
            self.console.send(f"{self.args.password}\n")
            log("LUKS passphrase sent")
        self.console.expect(r"login:", self.args.boot_timeout)
        self.console.send(f"{self.args.user}\n")
        self.console.expect(r"[Pp]assword[^\n]*:", 60)
        self.console.send(f"{self.args.password}\n")
        self.wait_shell()
        log("logged in on the serial console")
        self.verify_esp_size()
        self.verify_payload()

        self.console.send("sudo xgen status; echo E2E_STATUS\" \"_END\n")
        if self.console.expect_opt(r"[Pp]assword[^\n]*:", 10):
            self.console.send(f"{self.args.password}\n")
        _, seg = self.console.expect(r"E2E_STATUS _END", 90)
        if not re.search(r"running:\s+" + INSTALL_GENERATION, seg):
            raise E2EError(f"xgen status does not show running={INSTALL_GENERATION}:\n{seg}")
        if not re.search(r"default:\s+" + FIRST_BOOT_GENERATION, seg):
            raise E2EError(f"xgen status does not show default={FIRST_BOOT_GENERATION}:\n{seg}")
        log(f"status OK: running={INSTALL_GENERATION}, default={FIRST_BOOT_GENERATION}")

        # The first-boot generation is the default for the next boot, but the
        # current boot still runs the install generation. Verify the snapshot
        # that was just recorded from this live system.
        self.console.send(f"sudo xgen verify {FIRST_BOOT_GENERATION}; echo E2E_VERIFY\" \"_END\n")
        if self.console.expect_opt(r"[Pp]assword[^\n]*:", 10):
            self.console.send(f"{self.args.password}\n")
        _, seg = self.console.expect(r"E2E_VERIFY _END", 180)
        if f"live system matches generation {FIRST_BOOT_GENERATION}" not in seg:
            raise E2EError(f"xgen verify did not report a clean match:\n{seg}")
        log(f"verify OK: live system matches generation {FIRST_BOOT_GENERATION}")

        # Regression: generations recorded by the package hooks must never
        # freeze /var/lib/pacman/db.lck (it exists during the transaction).
        log("checking that hooks do not freeze pacman's db.lck")
        if self.args.backend == "xpm":
            seg = self.sudo_expect("xpm install --no-confirm --needed tree", "E2E_PKG", 300)
            if "installed successfully" not in seg:
                raise E2EError(f"xpm install did not report success:\n{seg[-800:]}")
            self.assert_installed("tree")
        else:
            self.console.send("sudo pacman -S --noconfirm tree >/dev/null 2>&1; echo E2E_PKG\" \"_END\n")
            if self.console.expect_opt(r"[Pp]assword[^\n]*:", 5):
                self.console.send(f"{self.args.password}\n")
            self.console.expect(r"E2E_PKG _END", 300)
        self.console.send("sudo xgen list | tail -3; echo E2E_GENLIST\" \"_END\n")
        _, seg_list = self.console.expect(r"E2E_GENLIST _END", 60)
        package_ids = re.findall(r"^(\d{4})\b", seg_list, re.M)
        if not any(int(generation) > int(FIRST_BOOT_GENERATION) for generation in package_ids):
            raise E2EError(
                f"the package hooks did not record a generation after "
                f"{FIRST_BOOT_GENERATION}:\n{seg_list[-600:]}"
            )
        self.console.send("sudo find /.snapshots -name 'db.*' -print; echo E2E_LOCK\" \"_END\n")
        _, seg = self.console.expect(r"E2E_LOCK _END", 90)
        if re.search(r"/\.snapshots/\S*db\.lck", seg):
            raise E2EError(f"a generation froze pacman's db.lck:\n{seg[-600:]}")
        log("db.lck regression OK (hooks recorded a generation, no lock inside)")

        if self.args.backend == "xpm":
            log("checking xpm history generation link and xpm diff current")
            seg = self.sudo_expect("xpm history", "E2E_XPM_HIST", 90)
            if not re.search(r"gen:\d{4}", seg):
                raise E2EError(f"xpm history has no generation link:\n{seg[-800:]}")
            seg = self.sudo_expect("xpm diff current", "E2E_XPM_DIFF", 120)
            if "No differences" not in seg:
                raise E2EError(f"xpm diff current is not clean:\n{seg[-800:]}")
            log("xpm history/diff OK")

            log("checking exact-name resolver and repo/name in the installed xpm")
            seg = self.sudo_expect("xpm -S -p power-profiles-daemon", "E2E_PPD", 180)
            if "power-profiles-daemon" not in seg or re.search(r"^tuned-ppd\b", seg, re.M):
                raise E2EError(f"xpm resolved the wrong provider:\n{seg[-800:]}")
            seg = self.sudo_expect("xpm -S -p extra/power-profiles-daemon", "E2E_PPD_REPO", 180)
            if "power-profiles-daemon" not in seg:
                raise E2EError(f"xpm repo/name failed:\n{seg[-800:]}")
            log("xpm exact-name/repo-name OK")

        # Newest-wins: the post-transaction generation must be the default and
        # the next boot must actually land on it.
        ids = re.findall(r"^(\d{4})\b", seg_list, re.M)
        if not ids:
            raise E2EError(f"could not read the generation list:\n{seg_list[-600:]}")
        newest = max(ids)
        expected_reason = "xpm" if self.args.backend == "xpm" else "pacman"
        seg = self.sudo_expect(
            f"cat /var/lib/x/generations/{newest}/manifest.json", "E2E_REASON", 60
        )
        if f'"reason": "{expected_reason}"' not in seg:
            raise E2EError(
                f"generation {newest} reason is not {expected_reason}:\n{seg[-600:]}"
            )
        log(f"generation reason OK: {newest} recorded because {expected_reason}")
        seg = self.sudo_expect("xgen status", "E2E_DEF1", 90)
        if not re.search(r"default:\s+" + newest, seg):
            raise E2EError(f"the newest generation {newest} is not the default:\n{seg[-600:]}")
        log(f"newest generation {newest} is the default; rebooting to prove it")
        self.reboot_and_login()
        seg = self.sudo_expect("xgen status", "E2E_DEF2", 90)
        if not re.search(r"running:\s+" + newest, seg):
            raise E2EError(f"the reboot did not land on generation {newest}:\n{seg[-600:]}")
        if not re.search(r"default:\s+" + newest, seg):
            raise E2EError(f"default after reboot is not {newest}:\n{seg[-600:]}")
        log(f"newest-wins OK: running/default = {newest} after reboot")

        # Every generation must stay selectable in the boot menu (no silent
        # retention to the last N) and the newest one must be the default.
        log("checking that every generation has a boot entry")
        for pkg in ("cowsay", "zip", "htop", "ncdu", "bmon"):
            if self.args.backend == "xpm":
                seg = self.sudo_expect(
                    f"xpm install --no-confirm --needed {pkg}",
                    f"E2E_PKG_{pkg}",
                    600,
                )
                if "installed successfully" not in seg:
                    raise E2EError(f"xpm install {pkg} failed:\n{seg[-800:]}")
            else:
                self.sudo_expect(f"pacman -S --noconfirm {pkg}", f"E2E_PKG_{pkg}", 600)
        seg_list = self.sudo_expect("xgen list", "E2E_GENLIST_ALL", 60)
        all_ids = sorted(set(re.findall(r"^(\d{4})\b", seg_list, re.M)), key=int)
        if len(all_ids) < 6:
            raise E2EError(f"expected at least 6 generations, got {all_ids}:\n{seg_list[-800:]}")
        newest = all_ids[-1]
        seg = self.sudo_expect(
            "find /boot/x/kernels -mindepth 1 -maxdepth 1 -type d -printf '%f\\n'",
            "E2E_KERNELS",
            60,
        )
        kernel_dirs = set(
            re.findall(r"([A-Za-z0-9_.-]+-[0-9a-f]{16})", seg)
        )
        if len(kernel_dirs) != 1:
            raise E2EError(
                f"expected one shared kernel copy for {len(all_ids)} generations, "
                f"got {sorted(kernel_dirs)}:\n{seg[-800:]}"
            )
        log(f"shared kernel copies OK: 1 copy for {len(all_ids)} generations")
        if self.args.bootloader == "grub":
            seg = self.sudo_expect("cat /boot/grub/custom.cfg", "E2E_MENU_CFG", 60)
            menu_count = len(re.findall(r'menuentry "X Linux \(gen ', seg))
            default_written = re.search(r"set default=x-gen-" + newest + r"\b", seg) is not None
        else:
            seg = self.sudo_expect("ls /boot/loader/entries", "E2E_MENU_CFG", 60)
            menu_count = len(set(re.findall(r"x-gen-\d{4}(?:-\S+)?\.conf", seg)))
            seg = self.sudo_expect("cat /boot/loader/loader.conf", "E2E_MENU_DEF", 60)
            default_written = re.search(
                r"default x-gen-" + newest + r"(?:-\S+)?\.conf", seg
            ) is not None
        if menu_count != len(all_ids):
            raise E2EError(
                f"boot menu has {menu_count} generation entries, expected {len(all_ids)} "
                f"({all_ids}):\n{seg[-800:]}"
            )
        if not default_written:
            raise E2EError(f"the boot menu default is not generation {newest}:\n{seg[-800:]}")
        seg = self.sudo_expect("xgen status", "E2E_DEF_MENU", 600)
        if not re.search(r"default:\s+" + newest, seg):
            raise E2EError(f"newest generation {newest} is not the default:\n{seg[-800:]}")
        log(f"boot menu OK: {menu_count} entries, newest {newest} is the default; rebooting")
        self.reboot_and_login()
        seg = self.sudo_expect("xgen status", "E2E_DEF_MENU_BOOT", 600)
        if not re.search(r"running:\s+" + newest, seg):
            raise E2EError(f"reboot landed on the wrong generation (expected {newest}):\n{seg[-800:]}")
        if not re.search(r"default:\s+" + newest, seg):
            raise E2EError(f"default after reboot is not {newest}:\n{seg[-800:]}")
        log(f"all-generations boot menu OK: running/default = {newest}")

        if self.args.multikernel:
            self.verify_multikernel()

        self.stop_qemu()
        log("phase 2 OK: installed system boots with a verified generation")

    def verify_multikernel(self) -> None:
        """Adds linux-lts, asserts per-kernel entries, reboots and removes it."""
        log("multikernel: installing linux-lts through 'x kernel install'")
        seg = self.sudo_expect("x kernel install linux-lts --yes", "E2E_MK_INSTALL", 900)
        if "installed linux-lts" not in seg:
            raise E2EError(f"x kernel install did not report linux-lts:\n{seg[-800:]}")
        self.assert_installed("linux-lts")
        self.assert_installed("linux-lts-headers")

        seg = self.sudo_expect(
            "sh -c 'for g in $(ls -1 /var/lib/x/generations | LC_ALL=C sort | tail -2); do echo GEN:$g; done'",
            "E2E_MK_GEN",
            60,
        )
        ids = re.findall(r"GEN:(\d{4})", seg)
        if not ids:
            raise E2EError(f"could not read the newest generation id:\n{seg[-600:]}")
        gen = ids[-1]
        seg = self.sudo_expect(f"cat /var/lib/x/generations/{gen}/boot/kernels.tsv", "E2E_MK_TS", 60)
        if "linux\t" not in seg or "linux-lts\t" not in seg:
            raise E2EError(f"generation {gen} does not archive both kernels:\n{seg[-600:]}")

        if self.args.bootloader == "systemd-boot":
            self.expect_ok("grep -rq vmlinuz-linux-lts /boot/loader/entries")
        else:
            self.expect_ok("grep -q vmlinuz-linux-lts /boot/grub/custom.cfg")
        log(f"multikernel: generation {gen} archives both kernels; the entry exists")

        self.reboot_and_login()
        self.assert_installed("linux-lts")
        self.expect_ok('test "$(cat /usr/lib/modules/$(uname -r)/pkgbase)" = "linux"')

        log("multikernel: the running kernel must be protected from removal")
        seg = self.sudo_expect("x kernel remove linux", "E2E_MK_GUARD", 60)
        if "cannot remove the running kernel" not in seg:
            raise E2EError(f"removing the running kernel was not refused:\n{seg[-600:]}")

        log("multikernel: removing linux-lts")
        seg = self.sudo_expect("x kernel remove linux-lts --yes", "E2E_MK_REMOVE", 600)
        if "removed linux-lts" not in seg:
            raise E2EError(f"x kernel remove did not report linux-lts:\n{seg[-800:]}")
        query = (
            "xpm query | awk '{print $1}' | grep -qx linux-lts"
            if self.args.backend == "xpm"
            else "pacman -Qq linux-lts >/dev/null 2>&1"
        )
        self.console.send(
            f'if {query}; then echo E2E_MK_GONE" "_FAIL; '
            'else echo E2E_MK_GONE" "_OK; fi\n'
        )
        _, seg = self.console.expect(r"E2E_MK_GONE _(?:OK|FAIL)", 30)
        if "E2E_MK_GONE _FAIL" in seg:
            raise E2EError("linux-lts is still installed after 'x kernel remove'")

        seg = self.sudo_expect(
            "sh -c 'for g in $(ls -1 /var/lib/x/generations | LC_ALL=C sort | tail -1); do echo GEN:$g; done'",
            "E2E_MK_GEN2",
            60,
        )
        ids = re.findall(r"GEN:(\d{4})", seg)
        gen2 = ids[-1] if ids else gen
        seg = self.sudo_expect(f"cat /var/lib/x/generations/{gen2}/boot/kernels.tsv", "E2E_MK_TS2", 60)
        if "linux-lts" in seg:
            raise E2EError(f"generation {gen2} still references linux-lts:\n{seg[-600:]}")

        # A frozen generation's /etc/fstab is intentionally patched to its own
        # subvol (xgen_patch_snapshot_fstab), so its /etc hash always differs
        # from the live tree; the package capture is the contract here.
        seg = self.sudo_expect(f"xgen verify {gen2}", "E2E_MK_VERIFY", 240)
        if not re.search(r"packages:\s*\n\s*\(match\)", seg):
            raise E2EError(f"xgen verify reports package drift after removing linux-lts:\n{seg[-800:]}")
        log("multikernel OK: install -> both entries + generation -> reboot -> remove")

    def run(self) -> int:
        try:
            self.prepare()
            if not self.args.skip_install:
                self.phase_install()
            self.phase_verify()
            log(
                f"E2E OK ({self.args.mode}, profile {self.args.profile}, "
                f"backend {self.args.backend})"
            )
            return 0
        except E2EError as exc:
            log(f"E2E FAILED: {exc}")
            log(f"serial log: {self.workdir / 'serial.log'}")
            return 1
        except Exception as exc:  # noqa: BLE001 - report and keep the logs
            log(f"E2E ERROR: {type(exc).__name__}: {exc}")
            log(f"serial log: {self.workdir / 'serial.log'}")
            return 2
        finally:
            self.cleanup()


def parse_args(argv: list[str]) -> argparse.Namespace:
    iso_default = sorted((X_DIR / "out").glob("*.iso"), key=os.path.getmtime)
    ap = argparse.ArgumentParser(
        description="E2E autoinstall test for the X live ISO (local QEMU).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    ap.add_argument("--mode", choices=("bios", "uefi"), default="uefi")
    ap.add_argument(
        "--iso",
        type=Path,
        default=iso_default[-1] if iso_default else None,
        help="live ISO (default: newest x/out/*.iso)",
    )
    ap.add_argument("--workdir", type=Path, default=WORKSPACE / "tmp" / "e2e")
    ap.add_argument(
        "--boot-menu-key",
        default="a",
        help="QEMU key sent to pick the autoinstall entry ('a' for the syslinux/GRUB hotkey, 'ret' for a systemd-boot default entry)",
    )
    ap.add_argument("--profile", default="core", choices=("core", "full"))
    ap.add_argument(
        "--backend",
        default="pacman",
        choices=("pacman", "xpm"),
        help="target package backend (JSON backend=... and X_INSTALL_BACKEND)",
    )
    ap.add_argument(
        "--xpm-repo",
        default="",
        help="override the [x] repo URL for the xpm backend (X_XPM_X_REPO)",
    )
    ap.add_argument("--bootloader", default="grub", choices=("grub", "systemd-boot"))
    ap.add_argument(
        "--esp-size",
        type=int,
        default=2,
        choices=range(1, 11),
        metavar="GIB",
        help="EFI System Partition size for full-disk installs (JSON esp_size=...)",
    )
    ap.add_argument(
        "--kernel",
        default="linux",
        choices=(
            "linux",
            "linux-lts",
            "linux-zen",
            "linux-hardened",
            "linux-rt",
            "linux-rt-lts",
            "linux-x",
            "linux-x-mainline",
        ),
        help="kernel installed by the installer (JSON kernel=...)",
    )
    ap.add_argument(
        "--nvidia",
        default="no",
        choices=("auto", "yes", "no"),
        help="NVIDIA driver selection seeded as nvidia=...",
    )
    ap.add_argument(
        "--multikernel",
        action="store_true",
        help="after install: add linux-lts via 'x kernel install', assert both boot entries, reboot and remove it",
    )
    ap.add_argument("--encryption", default="no", choices=("no", "yes"))
    ap.add_argument(
        "--desktop",
        default="none",
        choices=("none", "hyprland", "niri", "kde"),
        help="desktop to install (JSON desktop=...); default none",
    )
    ap.add_argument(
        "--hyprland",
        action="store_true",
        help="legacy alias for --desktop hyprland (online)",
    )
    ap.add_argument(
        "--agents",
        action="store_true",
        help="install opencode-bin + the Xscriptor AI bundle (JSON agents=yes)",
    )
    ap.add_argument(
        "--virt",
        action="store_true",
        help="install QEMU/KVM + libvirt + virt-manager and verify the stack (JSON virtualization=yes)",
    )
    ap.add_argument("--hostname", default="x-vm")
    ap.add_argument("--user", default="x")
    ap.add_argument("--password", default="secret")
    ap.add_argument("--disk-size", default="32G")
    ap.add_argument("--ram", type=int, default=4096)
    ap.add_argument("--cpus", type=int, default=4)
    ap.add_argument("--no-kvm", dest="kvm", action="store_false", default=True)
    ap.add_argument("--timeout", type=float, default=2700, help="install timeout (s)")
    ap.add_argument("--boot-timeout", type=float, default=300, help="installed boot timeout (s)")
    ap.add_argument(
        "--skip-install",
        action="store_true",
        help="reuse the installed disk of --workdir (skip phase 1)",
    )
    args = ap.parse_args(argv)
    if args.hyprland and args.desktop == "none":
        args.desktop = "hyprland"
    if args.iso is None:
        ap.error("no ISO in x/out; pass --iso")
    args.iso = args.iso.resolve()
    return args


if __name__ == "__main__":
    ns = parse_args(sys.argv[1:])
    try:
        sys.exit(E2E(ns).run())
    except KeyboardInterrupt:
        print("\n[e2e] interrupted")
        sys.exit(130)
