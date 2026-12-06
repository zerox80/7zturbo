#!/usr/bin/env python3
"""turbo7z – Dateien im Browser markieren und mit allen CPU-Kernen packen.

Formate: 7z, zip, tar.zst, tar.xz, tar.gz, tar.bz2, tar.lz4, tar.lz, tar.
Für jedes Format wird automatisch der schnellste installierte Packer genommen,
bevorzugt einer, der alle Kerne nutzt (7zz, zstd -T, xz -T, pigz, lbzip2,
pbzip2, lz4 -T, plzip). Läuft auf jedem Linux mit Python 3.8+, nur
Standardbibliothek. Fehlt 7-Zip, lädt Taste i das offizielle statische 7zz.

Aufruf:  turbo7z.py [STARTORDNER]

Browser:   ↑↓ bewegen   ⎵ markieren   ⏎ → Ordner öffnen   ← ⌫ zurück
           a alle im Ordner   u alle abwählen   . versteckte Dateien
Packen:    f/F Format   s/S Stufe   t/T Threads   o Ziel   p PACKEN   q Ende
"""

import argparse
import curses
import io
import locale
import os
import platform
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import threading
import time
import urllib.parse
import urllib.request

LOCAL_BIN = os.path.expanduser("~/.local/bin")
LEVELS = [(0, "Speichern"), (1, "Turbo"), (3, "Schnell"), (5, "Normal"), (7, "Maximum"), (9, "Ultra")]


# ───────────────────────── System ─────────────────────────

def which(name):
    p = shutil.which(name)
    if p:
        return p
    p = os.path.join(LOCAL_BIN, name)
    return p if os.access(p, os.X_OK) else None


def usable_cpus():
    """Kerne, die dieser Prozess wirklich nutzen darf (taskset, cgroups, Container)."""
    try:
        n = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        n = os.cpu_count() or 1
    try:
        quota, period = open("/sys/fs/cgroup/cpu.max").read().split()[:2]
        if quota != "max":
            n = min(n, max(1, -(-int(quota) // int(period))))
    except (OSError, ValueError):
        pass
    try:
        q = int(open("/sys/fs/cgroup/cpu/cpu.cfs_quota_us").read())
        p = int(open("/sys/fs/cgroup/cpu/cpu.cfs_period_us").read())
        if q > 0 and p > 0:
            n = min(n, max(1, -(-q // p)))
    except (OSError, ValueError):
        pass
    return max(1, n)


def find_7z():
    for name in ("7zz", "7z", "7za", "7zr"):
        p = which(name)
        if p:
            return p
    return None


def arch_tag():
    m = platform.machine().lower()
    if m in ("x86_64", "amd64"):
        return "x64"
    if m in ("aarch64", "arm64", "armv8l", "armv8b"):
        return "arm64"
    if m.startswith("arm"):
        return "arm"
    if m in ("i386", "i486", "i586", "i686", "x86"):
        return "x86"
    return None


def install_7zz(log):
    """Neuestes offizielles 7-Zip für Linux (statisch gelinkt) nach ~/.local/bin/7zz."""
    tag = arch_tag()
    if not tag:
        raise RuntimeError(f"Keine offizielle 7-Zip-Version für {platform.machine()}")
    base = "https://www.7-zip.org/download.html"
    log("Suche neueste Version auf 7-zip.org …")
    page = urllib.request.urlopen(base, timeout=20).read().decode("latin-1")
    links = re.findall(rf'href="([^"]*?7z(\d{{4}})-linux-{tag}\.tar\.xz)"', page)
    if not links:
        raise RuntimeError("Download-Link nicht gefunden")
    url = urllib.parse.urljoin(base, max(links, key=lambda x: int(x[1]))[0])
    log(f"Lade {url} …")
    data = urllib.request.urlopen(url, timeout=120).read()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:xz") as tf:
        members = {m.name.rsplit("/", 1)[-1]: m for m in tf.getmembers() if m.isfile()}
        m = members.get("7zzs") or members.get("7zz")     # 7zzs = statisch, läuft überall
        if m is None:
            raise RuntimeError("7zz nicht im Archiv")
        blob = tf.extractfile(m).read()
    os.makedirs(LOCAL_BIN, exist_ok=True)
    dest = os.path.join(LOCAL_BIN, "7zz")
    with open(dest + ".part", "wb") as f:
        f.write(blob)
    os.chmod(dest + ".part", 0o755)
    os.replace(dest + ".part", dest)
    return dest


# ───────────────────────── Formate und Packer ─────────────────────────

def lv(table, level):
    return table[level]


# Stufe → Parameter je Packer
ZSTD = {0: ["--fast=4"], 1: ["-1"], 3: ["-3"], 5: ["-9"], 7: ["-15"], 9: ["-19"]}
XZ = {0: ["-0"], 1: ["-1"], 3: ["-3"], 5: ["-6"], 7: ["-8"], 9: ["-9"]}
GZ = {0: ["-1"], 1: ["-1"], 3: ["-3"], 5: ["-6"], 7: ["-8"], 9: ["-9"]}
LZ4 = {0: ["--fast=8"], 1: ["-1"], 3: ["-3"], 5: ["-6"], 7: ["-9"], 9: ["-12"]}
LZIP = {0: ["-0"], 1: ["-1"], 3: ["-3"], 5: ["-6"], 7: ["-8"], 9: ["-9"]}


def tar_backends(fmt, level, n, seven):
    """Liste möglicher Packer (bester zuerst): (Name, Befehl, mehrkernig).
    Befehl None = eingebauter Mehrkern-Packer in Python (läuft überall)."""
    s7 = os.path.basename(seven) if seven else ""
    c = []
    if fmt == "tar.zst":
        c.append(("zstd", ["zstd", "-q", f"-T{n}"] + lv(ZSTD, level) + ["-c"], True))
        c.append(("intern zstd", None, True))
    elif fmt == "tar.xz":
        if s7 in ("7zz", "7z", "7za"):
            c.append((s7, [seven, "a", "-txz", f"-mx={max(1, level)}", f"-mmt={n}", "-si", "-so", "-an", "-bso0", "-bsp0"], True))
        c.append(("xz", ["xz", "-q", f"-T{n}"] + lv(XZ, level) + ["-c"], True))
        c.append(("intern lzma", None, True))
    elif fmt == "tar.gz":
        c.append(("pigz", ["pigz", "-p", str(n)] + lv(GZ, level) + ["-c"], True))
        c.append(("intern zlib", None, True))
        c.append(("gzip", ["gzip"] + lv(GZ, level) + ["-c"], False))
    elif fmt == "tar.bz2":
        c.append(("lbzip2", ["lbzip2", "-n", str(n)] + lv(GZ, level) + ["-c"], True))
        c.append(("pbzip2", ["pbzip2", f"-p{n}"] + lv(GZ, level) + ["-c"], True))
        if s7 in ("7zz", "7z", "7za"):
            c.append((s7, [seven, "a", "-tbzip2", f"-mx={max(1, level)}", f"-mmt={n}", "-si", "-so", "-an", "-bso0", "-bsp0"], True))
        c.append(("intern bz2", None, True))
        c.append(("bzip2", ["bzip2"] + lv(GZ, level) + ["-c"], False))
    elif fmt == "tar.lz4":
        c.append(("lz4", ["lz4", "-q", f"-T{n}"] + lv(LZ4, level) + ["-c"], True))
    elif fmt == "tar.lz":
        c.append(("plzip", ["plzip", "-n", str(n)] + lv(LZIP, level) + ["-c"], True))
        c.append(("lzip", ["lzip"] + lv(LZIP, level) + ["-c"], False))
    return c


FORMAT_NAMES = ["7z", "zip", "tar.zst", "tar.xz", "tar.gz", "tar.bz2", "tar.lz4", "tar.lz", "tar"]
MISSING_HINT = {
    "7z": "7-Zip fehlt – Taste i lädt es", "zip": "7-Zip fehlt – Taste i lädt es",
    "tar.zst": "Paket zstd installieren", "tar.xz": "Paket xz installieren",
    "tar.gz": "Paket pigz oder gzip installieren", "tar.bz2": "Paket lbzip2/pbzip2/bzip2 installieren",
    "tar.lz4": "Paket lz4 installieren", "tar.lz": "Paket plzip oder lzip installieren",
    "tar": "Paket tar installieren",
}


def lz4_multithread(path):
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=5)
        return "multithread" in (out.stdout + out.stderr)
    except (OSError, subprocess.SubprocessError):
        return False


def resolve(fmt, level, n, seven):
    """→ dict(kind, name, multi, cmd) oder None, wenn kein Packer da ist."""
    if fmt in ("7z", "zip"):
        if not seven or (fmt == "zip" and os.path.basename(seven) == "7zr"):
            return None
        return {"kind": "7z", "name": os.path.basename(seven), "multi": True,
                "cmd": [seven, "a", f"-t{fmt}", f"-mx={level}", f"-mmt={n}",
                        "-bsp1", "-bso0", "-bse2", "-y", "--"]}
    if not which("tar"):
        return None
    if fmt == "tar":
        return {"kind": "tar", "name": "tar", "multi": False, "cmd": None}
    for name, cmd, multi in tar_backends(fmt, level, n, seven):
        if cmd is None:
            codec = internal_codec(fmt, level, n) if n > 1 else None
            if codec:
                return {"kind": "tar", "name": name, "multi": True, "cmd": None, "codec": codec}
            continue
        path = which(cmd[0])
        if path:
            if name == "lz4" and not lz4_multithread(path):
                cmd = [x for x in cmd if not x.startswith("-T")]
                multi = False
            return {"kind": "tar", "name": name, "multi": multi, "cmd": [path] + cmd[1:]}
    return None


def mem_available():
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError):
        pass
    return 2 << 30


def internal_codec(fmt, level, n):
    """Eingebauter Mehrkern-Packer: Datenstrom in Blöcke teilen, Blöcke parallel
    packen (zlib/bz2/lzma/zstd geben dabei den GIL frei) und als gültige
    Mehrteil-Datei (gzip-Member, bzip2-/xz-Streams, zstd-Frames) aneinanderhängen.
    → (Funktion, Blockgröße, Threads) oder None."""
    if fmt == "tar.gz":
        import zlib
        lvl = int(GZ[level][0][1:])

        def comp(data):
            c = zlib.compressobj(lvl, zlib.DEFLATED, 31, 9)
            return c.compress(data) + c.flush()
        return comp, 8 << 20, n
    if fmt == "tar.bz2":
        import bz2
        lvl = int(GZ[level][0][1:])
        return (lambda data: bz2.compress(data, lvl)), 9 << 20, n
    if fmt == "tar.xz":
        import lzma
        preset = int(XZ[level][0][1:])
        dict_size = {0: 256 << 10, 1: 1 << 20, 2: 2 << 20, 3: 4 << 20, 4: 4 << 20, 5: 8 << 20,
                     6: 8 << 20, 7: 16 << 20, 8: 32 << 20, 9: 64 << 20}[preset]
        chunk = max(8 << 20, 3 * dict_size)
        per_thread = 12 * dict_size + 3 * chunk            # Encoder + Puffer
        n = max(1, min(n, int(mem_available() * 0.6) // per_thread))
        return (lambda data: lzma.compress(data, format=lzma.FORMAT_XZ, preset=preset)), chunk, n
    if fmt == "tar.zst":
        try:
            from compression import zstd   # Python 3.14+
        except ImportError:
            return None
        lvl = {0: 1, 1: 1, 3: 3, 5: 9, 7: 15, 9: 19}[level]
        return (lambda data: zstd.compress(data, level=lvl)), 8 << 20, n
    return None


# ───────────────────────── Packvorgänge ─────────────────────────

class SizeScan(threading.Thread):
    """Bytes der markierten Pfade im Hintergrund zählen (für Fortschritt/Tempo)."""

    def __init__(self, paths):
        super().__init__(daemon=True)
        self.paths = list(paths)
        self.bytes = 0
        self.files = 0
        self.done = False
        self.stop = False
        self.start()

    def run(self):
        stack = []
        for p in self.paths:
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode):
                stack.append(p)
            else:
                self.bytes += st.st_size
                self.files += 1
        while stack and not self.stop:
            d = stack.pop()
            try:
                with os.scandir(d) as it:
                    for e in it:
                        try:
                            if e.is_dir(follow_symlinks=False):
                                stack.append(e.path)
                            else:
                                self.bytes += e.stat(follow_symlinks=False).st_size
                                self.files += 1
                        except OSError:
                            pass
            except OSError:
                pass
        self.done = True


def kill_group(proc):
    if proc and proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait()


PROGRESS_RE = re.compile(rb"^\s*(\d{1,3})%\s*(?:\d+\s*)?(?:[+UAR=-]\s+)?(.*)$")


class SevenJob:
    """7z/zip direkt mit 7-Zip; Fortschritt kommt von 7-Zip selbst."""

    def __init__(self, cmd, sources, out):
        self.out = out
        self.pct = 0
        self.bytes = 0
        self.current = ""
        self.err = []
        self.cancelled = False
        self.t0 = time.monotonic()
        self.t1 = None
        self.proc = subprocess.Popen(cmd + [out] + sources, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     start_new_session=True)
        threading.Thread(target=self._out, daemon=True).start()
        threading.Thread(target=self._errs, daemon=True).start()

    def _out(self):
        buf = b""
        while True:
            chunk = self.proc.stdout.read1(65536)
            if not chunk:
                break
            parts = re.split(rb"[\x08\r\n]+", buf + chunk)
            buf = parts[-1][-4096:]
            for p in parts:
                m = PROGRESS_RE.match(p)
                if m:
                    self.pct = min(100, int(m.group(1)))
                    if m.group(2).strip():
                        self.current = m.group(2).strip().decode("utf-8", "replace")
        self.proc.wait()
        self.t1 = time.monotonic()

    def _errs(self):
        for line in self.proc.stderr:
            line = line.decode("utf-8", "replace").rstrip()
            if line:
                self.err = (self.err + [line])[-20:]

    def running(self):
        return self.t1 is None

    def scanning_path(self):
        """Ordner/Datei, die 7-Zip gerade offen hat (sichtbar machen, solange es 0 % zeigt)."""
        fd_dir = f"/proc/{self.proc.pid}/fd"
        try:
            for fd in os.listdir(fd_dir):
                try:
                    p = os.readlink(os.path.join(fd_dir, fd))
                except OSError:
                    continue
                if p.startswith("/") and not p.startswith("/dev/") and not p.startswith(self.out):
                    return p
        except OSError:
            pass
        return ""

    def ok(self):
        return self.proc.returncode == 0

    def warn_only(self):
        return self.proc.returncode == 1

    def cancel(self):
        self.cancelled = True
        kill_group(self.proc)
        for p in (self.out, self.out + ".tmp"):
            try:
                os.remove(p)
            except OSError:
                pass


class TarJob:
    """tar → (zählen) → Packer → Datei. Fortschritt = gelesene Bytes / Gesamtgröße."""

    def __init__(self, comp_cmd, sources, out, total_fn, codec=None):
        self.out = out
        self.codec = codec
        self.failed = False
        self.total_fn = total_fn
        self.bytes = 0
        self.current = ""
        self.err = []
        self.cancelled = False
        self.t0 = time.monotonic()
        self.t1 = None
        args = ["tar", "-cvf", "-"]
        for s in sources:
            parent, name = os.path.split(os.path.normpath(s))
            args += ["-C", parent or "/", ("./" + name) if name.startswith("-") else name]
        self.outf = open(out, "xb")
        self.tar = subprocess.Popen([which("tar")] + args[1:], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    start_new_session=True)
        self.comp = None
        if comp_cmd:
            self.comp = subprocess.Popen(comp_cmd, stdin=subprocess.PIPE, stdout=self.outf,
                                         stderr=subprocess.PIPE, start_new_session=True)
            threading.Thread(target=self._errs, args=(self.comp.stderr, ""), daemon=True).start()
        threading.Thread(target=self._tar_err, daemon=True).start()
        threading.Thread(target=self._pump, daemon=True).start()

    @property
    def pct(self):
        total = self.total_fn()
        if not total:
            return 0
        return min(99, int(100 * self.bytes / total)) if self.running() else 100

    def _pump_internal(self, src):
        from collections import deque
        from concurrent.futures import ThreadPoolExecutor
        comp, chunk, n = self.codec
        out = self.outf
        pending = deque()
        with ThreadPoolExecutor(max_workers=n) as pool:
            eof = False
            while not eof or pending:
                while not eof and len(pending) < n + 2:
                    parts, got = [], 0
                    while got < chunk:
                        b = os.read(src, min(1 << 20, chunk - got))
                        if not b:
                            eof = True
                            break
                        parts.append(b)
                        got += len(b)
                    if got:
                        self.bytes += got
                        pending.append(pool.submit(comp, b"".join(parts)))
                if pending:
                    out.write(pending.popleft().result())
                if self.cancelled:
                    for f in pending:
                        f.cancel()
                    return

    def _pump(self):
        src = self.tar.stdout.fileno()
        if self.codec:
            try:
                self._pump_internal(src)
            except Exception as e:  # MemoryError, Schreibfehler …
                self.failed = True
                if not self.cancelled:
                    self.err.append(f"Packen: {e}")
                kill_group(self.tar)
            finally:
                self.tar.wait()
                self.outf.close()
                self.t1 = time.monotonic()
            return
        dst = self.comp.stdin.fileno() if self.comp else self.outf.fileno()
        splice = getattr(os, "splice", None)
        try:
            while True:
                n = 0
                if splice:
                    try:
                        n = splice(src, dst, 1 << 20)
                    except OSError as e:
                        if e.errno in (22, 38):   # EINVAL/ENOSYS → normal kopieren
                            splice = None
                            continue
                        raise
                else:
                    chunk = os.read(src, 1 << 20)
                    n = len(chunk)
                    view = memoryview(chunk)
                    while view:
                        view = view[os.write(dst, view):]
                if n == 0:
                    break
                self.bytes += n
        except OSError as e:
            if not self.cancelled:
                self.err.append(f"Datenstrom: {e}")
        finally:
            if self.comp:
                try:
                    self.comp.stdin.close()
                except OSError:
                    pass
            self.tar.wait()
            if self.comp:
                self.comp.wait()
            self.outf.close()
            self.t1 = time.monotonic()

    def _tar_err(self):
        for line in self.tar.stderr:
            line = line.decode("utf-8", "replace").rstrip()
            if line.startswith("tar: ") or line.startswith("bsdtar: "):
                self.err = (self.err + [line])[-20:]
            elif line:
                self.current = line

    def _errs(self, stream, prefix):
        for line in stream:
            line = line.decode("utf-8", "replace").rstrip()
            if line:
                self.err = (self.err + [prefix + line])[-20:]

    def running(self):
        return self.t1 is None

    def ok(self):
        return (self.tar.returncode == 0 and not self.failed
                and (not self.comp or self.comp.returncode == 0))

    def warn_only(self):
        return (self.tar.returncode == 1 and not self.failed
                and (not self.comp or self.comp.returncode == 0))

    def cancel(self):
        self.cancelled = True
        kill_group(self.tar)
        kill_group(self.comp)
        deadline = time.monotonic() + 3
        while self.t1 is None and time.monotonic() < deadline:
            time.sleep(0.02)
        try:
            os.remove(self.out)
        except OSError:
            pass


class CpuMeter:
    def __init__(self):
        self.last = self._read()

    @staticmethod
    def _read():
        try:
            with open("/proc/stat") as f:
                v = [int(x) for x in f.readline().split()[1:]]
            return sum(v), v[3] + (v[4] if len(v) > 4 else 0)
        except (OSError, ValueError, IndexError):
            return None

    def usage(self):
        now = self._read()
        if not now or not self.last:
            return None
        dt, di = now[0] - self.last[0], now[1] - self.last[1]
        self.last = now
        return max(0.0, min(1.0, 1 - di / dt)) if dt > 0 else None


# ───────────────────────── Hilfen ─────────────────────────

def human(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def clock(s):
    s = int(s)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60:02d}:{s % 60:02d}"


def free_name(path):
    if not os.path.exists(path):
        return path
    for ext in sorted(("." + f for f in FORMAT_NAMES), key=len, reverse=True):
        if path.endswith(ext):
            base = path[:-len(ext)]
            break
    else:
        base, ext = os.path.splitext(path)
    i = 2
    while os.path.exists(f"{base} ({i}){ext}"):
        i += 1
    return f"{base} ({i}){ext}"


# ───────────────────────── TUI ─────────────────────────

class UI:
    def __init__(self, stdscr, start):
        self.s = stdscr
        self.cpus = usable_cpus()
        self.threads = self.cpus
        self.seven = find_7z()
        self.fmt_i = FORMAT_NAMES.index("7z") if self.seven else FORMAT_NAMES.index("tar.zst")
        self.lvl_i = 1
        self.cwd = os.path.abspath(start)
        self.hidden = True
        self.marked = []          # Reihenfolge der Markierung bleibt erhalten
        self.cursor = 0
        self.top = 0
        self.entries = []
        self.msg = ""
        self.out = None           # None = automatisch
        self.sizes = SizeScan([])
        self.backend_cache = {}
        self.load_dir()
        curses.curs_set(0)
        self.C = {}
        if curses.has_colors():
            curses.start_color()
            try:
                curses.use_default_colors()
                bg = -1
            except curses.error:
                bg = curses.COLOR_BLACK
            cols = (curses.COLOR_CYAN, curses.COLOR_GREEN, curses.COLOR_YELLOW, curses.COLOR_RED, curses.COLOR_BLUE)
            for i, c in enumerate(cols, 1):
                curses.init_pair(i, c, bg)
            self.C = {k: curses.color_pair(i) for i, k in enumerate(("acc", "ok", "warn", "err", "dir"), 1)}

    # ── Helfer ──
    def col(self, k):
        return self.C.get(k, 0)

    def put(self, y, x, text, attr=0):
        h, w = self.s.getmaxyx()
        if 0 <= y < h and 0 <= x < w - 1:
            try:
                self.s.addnstr(y, x, text, w - 1 - x, attr)
            except curses.error:
                pass

    def fmt(self):
        return FORMAT_NAMES[self.fmt_i]

    def level(self):
        return LEVELS[self.lvl_i][0]

    def backend(self):
        key = (self.fmt(), self.level(), self.threads, self.seven)
        if key not in self.backend_cache:
            self.backend_cache[key] = resolve(self.fmt(), self.level(), self.threads, self.seven)
        return self.backend_cache[key]

    def target(self):
        if self.out:
            return self.out
        if not self.marked:
            return ""
        first = self.marked[0]
        parent = os.path.dirname(first)
        name = os.path.basename(first) if len(self.marked) == 1 else (os.path.basename(parent) or "archiv")
        if len(self.marked) == 1 and os.path.isfile(first):
            name = os.path.splitext(name)[0] or name
        folder = parent if os.access(parent, os.W_OK) else os.path.expanduser("~")
        return free_name(os.path.join(folder, f"{name}.{self.fmt()}"))

    def marks_changed(self):
        self.sizes.stop = True
        self.sizes = SizeScan(self.marked)

    # ── Browser ──
    def load_dir(self, select=None):
        items = []
        try:
            with os.scandir(self.cwd) as it:
                for e in it:
                    if not self.hidden and e.name.startswith("."):
                        continue
                    try:
                        isdir = e.is_dir(follow_symlinks=False)
                        size = 0 if isdir else e.stat(follow_symlinks=False).st_size
                    except OSError:
                        isdir, size = False, 0
                    items.append((not isdir, e.name.lower(), e.name, isdir, size, e.is_symlink()))
            self.msg = ""
        except OSError as ex:
            self.msg = f"Nicht lesbar: {ex.strerror}"
        items.sort()
        self.entries = [(name, isdir, size, link) for _, _, name, isdir, size, link in items]
        self.cursor = 0
        self.top = 0
        if select:
            for i, ent in enumerate(self.entries):
                if ent[0] == select:
                    self.cursor = i
                    break

    def draw(self):
        s = self.s
        s.erase()
        h, w = s.getmaxyx()
        # Kopf
        self.put(0, 0, " turbo7z ", curses.A_REVERSE | curses.A_BOLD)
        path = self.cwd if len(self.cwd) < w - 40 else "…" + self.cwd[-(w - 41):]
        self.put(0, 10, path, curses.A_BOLD)
        if self.marked:
            sz = self.sizes
            info = f" {len(self.marked)} markiert · {human(sz.bytes)}{'' if sz.done else ' …'} "
            self.put(0, max(10 + len(path) + 2, w - len(info) - 1), info, self.col("ok") | curses.A_BOLD)

        # Liste
        list_h = max(1, h - 6)
        if self.cursor < self.top:
            self.top = self.cursor
        elif self.cursor >= self.top + list_h:
            self.top = self.cursor - list_h + 1
        marked = set(self.marked)
        if not self.entries:
            self.put(2, 4, "(leer)", curses.A_DIM)
        for row, i in enumerate(range(self.top, min(len(self.entries), self.top + list_h))):
            name, isdir, size, link = self.entries[i]
            y = 1 + row
            full = os.path.join(self.cwd, name)
            is_m = full in marked
            sel = i == self.cursor
            base = curses.A_REVERSE if sel else 0
            if sel:
                self.put(y, 0, " " * (w - 1), base)
            self.put(y, 1, "[✓]" if is_m else "[ ]", base | (self.col("ok") | curses.A_BOLD if is_m else curses.A_DIM))
            label = name + ("/" if isdir else "") + (" →" if link else "")
            attr = base | (self.col("dir") | curses.A_BOLD if isdir else 0) | (self.col("ok") if is_m else 0)
            self.put(y, 5, label, attr)
            if not isdir:
                sz = human(size)
                self.put(y, w - len(sz) - 2, sz, base | curses.A_DIM)
        if len(self.entries) > list_h:
            self.put(h - 6, w - 12, f"{self.cursor + 1}/{len(self.entries)}", curses.A_DIM)

        # Einstellungen
        y = h - 5
        self.put(y, 0, "─" * (w - 1), curses.A_DIM)
        b = self.backend()
        lvl = LEVELS[self.lvl_i]
        self.put(y + 1, 1, "Format ", curses.A_BOLD)
        self.put(y + 1, 8, f"‹{self.fmt()}›", self.col("acc") | curses.A_BOLD)
        x = 8 + len(self.fmt()) + 3
        if b:
            tag = f"{b['name']} · {'alle Kerne' if b['multi'] else 'nur 1 Kern'}"
            self.put(y + 1, x, tag, self.col("ok") if b["multi"] else self.col("warn"))
        else:
            self.put(y + 1, x, MISSING_HINT[self.fmt()], self.col("err"))
        x2 = max(x + 28, 44)
        self.put(y + 1, x2, "Stufe ", curses.A_BOLD)
        self.put(y + 1, x2 + 6, f"‹{lvl[1]}›", self.col("acc"))
        self.put(y + 1, x2 + 18, "Threads ", curses.A_BOLD)
        self.put(y + 1, x2 + 26, f"‹{self.threads}/{self.cpus}›", self.col("acc"))
        self.put(y + 2, 1, "Ziel   ", curses.A_BOLD)
        tgt = self.target() or "(erst etwas markieren)"
        self.put(y + 2, 8, tgt if len(tgt) < w - 10 else "…" + tgt[-(w - 11):], curses.A_DIM if not self.marked else 0)
        if self.msg:
            self.put(y + 3, 1, self.msg, self.col("warn"))
        keys = " ⎵ markieren  ⏎ öffnen  ← zurück  a alle  u keine  f/F Format  s/S Stufe  t/T Threads  o Ziel  p PACKEN  q Ende "
        self.put(h - 1, 0, keys.ljust(w - 1), curses.A_REVERSE)
        s.refresh()

    def toggle(self, full):
        if full in self.marked:
            self.marked.remove(full)
        else:
            # Eltern/Kinder nicht doppelt packen
            self.marked = [m for m in self.marked if not (m.startswith(full + os.sep) or full.startswith(m + os.sep))]
            self.marked.append(full)
        self.out = None if not self.out or not self.marked else self.out
        self.marks_changed()

    def loop(self):
        self.s.timeout(400)
        while True:
            self.draw()
            ch = self.s.getch()
            if ch == -1:
                continue
            n = len(self.entries)
            h, _ = self.s.getmaxyx()
            page = max(1, h - 7)
            cur = self.entries[self.cursor] if n else None
            if ch in (ord("q"), 27):
                return
            elif ch in (curses.KEY_UP, ord("k")):
                self.cursor = max(0, self.cursor - 1)
            elif ch in (curses.KEY_DOWN, ord("j")):
                self.cursor = min(max(0, n - 1), self.cursor + 1)
            elif ch == curses.KEY_PPAGE:
                self.cursor = max(0, self.cursor - page)
            elif ch == curses.KEY_NPAGE:
                self.cursor = min(max(0, n - 1), self.cursor + page)
            elif ch in (curses.KEY_HOME, ord("g")):
                self.cursor = 0
            elif ch in (curses.KEY_END, ord("G")):
                self.cursor = max(0, n - 1)
            elif ch in (ord(" "), curses.KEY_IC) and cur:
                self.toggle(os.path.join(self.cwd, cur[0]))
                self.cursor = min(max(0, n - 1), self.cursor + 1)
            elif ch in (10, 13, curses.KEY_ENTER, curses.KEY_RIGHT, ord("l")) and cur:
                if cur[1]:
                    self.cwd = os.path.join(self.cwd, cur[0])
                    self.load_dir()
                elif ch in (10, 13, curses.KEY_ENTER):
                    self.toggle(os.path.join(self.cwd, cur[0]))
            elif ch in (curses.KEY_LEFT, curses.KEY_BACKSPACE, 127, 8, ord("h")):
                parent = os.path.dirname(self.cwd)
                if parent != self.cwd:
                    old = os.path.basename(self.cwd)
                    self.cwd = parent
                    self.load_dir(select=old)
            elif ch == ord("a"):
                fulls = [os.path.join(self.cwd, e[0]) for e in self.entries]
                if fulls and all(f in self.marked for f in fulls):
                    self.marked = [m for m in self.marked if m not in fulls]
                else:
                    for f in fulls:
                        if f not in self.marked:
                            self.marked = [m for m in self.marked if not m.startswith(f + os.sep)]
                            self.marked.append(f)
                self.marks_changed()
            elif ch == ord("u"):
                self.marked = []
                self.out = None
                self.marks_changed()
            elif ch == ord("."):
                self.hidden = not self.hidden
                self.load_dir(select=cur[0] if cur else None)
            elif ch in (ord("f"), ord("F")):
                d = 1 if ch == ord("f") else -1
                self.fmt_i = (self.fmt_i + d) % len(FORMAT_NAMES)
                if self.out:
                    self.out = self.retarget(self.out)
            elif ch in (ord("s"), ord("+")):
                self.lvl_i = min(len(LEVELS) - 1, self.lvl_i + 1)
            elif ch in (ord("S"), ord("-")):
                self.lvl_i = max(0, self.lvl_i - 1)
            elif ch == ord("t"):
                self.threads = self.threads % self.cpus + 1 if self.threads < self.cpus else 1
            elif ch == ord("T"):
                self.threads = self.threads - 1 if self.threads > 1 else self.cpus
            elif ch == ord("o"):
                p = self.prompt("Ziel: ", self.target() or os.path.join(self.cwd, "archiv." + self.fmt()))
                if p:
                    self.out = os.path.abspath(os.path.expanduser(p))
            elif ch == ord("i"):
                self.do_install()
            elif ch == curses.KEY_F5 or ch == ord("p"):
                self.start()

    def retarget(self, path):
        for ext in sorted(("." + f for f in FORMAT_NAMES), key=len, reverse=True):
            if path.endswith(ext):
                return path[:-len(ext)] + "." + self.fmt()
        return path + "." + self.fmt()

    # ── Zeileneingabe ──
    def prompt(self, label, text=""):
        curses.curs_set(1)
        self.s.timeout(-1)
        pos = len(text)
        try:
            while True:
                h, w = self.s.getmaxyx()
                y = h - 2
                room = max(10, w - len(label) - 2)
                start = max(0, pos - room + 1)
                self.s.move(y, 0)
                self.s.clrtoeol()
                self.put(y, 0, label, curses.A_BOLD)
                self.put(y, len(label), text[start:start + room])
                self.s.move(y, min(w - 2, len(label) + pos - start))
                ch = self.s.get_wch()
                if ch in ("\n", "\r") or ch == curses.KEY_ENTER:
                    return text
                if ch == "\x1b":
                    return None
                if ch in (curses.KEY_BACKSPACE, "\x7f", "\x08"):
                    if pos:
                        text, pos = text[:pos - 1] + text[pos:], pos - 1
                elif ch == curses.KEY_DC:
                    text = text[:pos] + text[pos + 1:]
                elif ch == curses.KEY_LEFT:
                    pos = max(0, pos - 1)
                elif ch == curses.KEY_RIGHT:
                    pos = min(len(text), pos + 1)
                elif ch in (curses.KEY_HOME, "\x01"):
                    pos = 0
                elif ch in (curses.KEY_END, "\x05"):
                    pos = len(text)
                elif ch == "\x15":
                    text, pos = "", 0
                elif isinstance(ch, str) and ch.isprintable():
                    text, pos = text[:pos] + ch + text[pos:], pos + 1
        finally:
            curses.curs_set(0)
            self.s.timeout(400)

    def do_install(self):
        if self.seven and os.path.basename(self.seven) in ("7zz", "7z"):
            self.msg = f"7-Zip ist schon da: {self.seven}"
            return
        ans = self.prompt("Offizielles 7-Zip (statisch) von 7-zip.org nach ~/.local/bin laden? (j/n) ", "")
        if not ans or ans.strip().lower() not in ("j", "ja", "y", "yes"):
            self.msg = "Abgebrochen."
            return
        h, _ = self.s.getmaxyx()

        def log(t):
            self.s.move(h - 2, 0)
            self.s.clrtoeol()
            self.put(h - 2, 1, t, self.col("acc"))
            self.s.refresh()
        try:
            self.seven = install_7zz(log)
            self.backend_cache.clear()
            self.msg = f"Installiert: {self.seven}"
        except Exception as e:  # Netz, Proxy, Architektur …
            self.msg = f"Download fehlgeschlagen: {e}"

    # ── Packen ──
    def start(self):
        if not self.marked:
            self.msg = "Erst mit der Leertaste etwas markieren."
            return
        b = self.backend()
        if not b:
            self.msg = MISSING_HINT[self.fmt()]
            return
        missing = [m for m in self.marked if not os.path.lexists(m)]
        if missing:
            self.msg = f"Gibt es nicht mehr: {missing[0]}"
            return
        out = free_name(self.target())
        try:
            os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
            if b["kind"] == "7z":
                job = SevenJob(b["cmd"], list(self.marked), out)
            else:
                sizes = self.sizes
                job = TarJob(b["cmd"], list(self.marked), out, lambda: sizes.bytes if sizes.done else 0,
                             codec=b.get("codec"))
        except OSError as e:
            self.msg = f"Start fehlgeschlagen: {e}"
            return
        self.progress(job, b)
        self.out = None
        self.load_dir(select=self.entries[self.cursor][0] if self.entries else None)

    def progress(self, job, b):
        cpu = CpuMeter()
        usage, last_cpu = None, 0.0
        self.s.timeout(200)
        try:
            while True:
                now = time.monotonic()
                if now - last_cpu >= 0.5:
                    u = cpu.usage()
                    usage = u if u is not None else usage
                    last_cpu = now
                self.draw_job(job, b, usage)
                if not job.running():
                    break
                ch = self.s.getch()
                if ch in (ord("c"), ord("q"), 27):
                    job.cancel()
                    break
        except KeyboardInterrupt:
            job.cancel()
            raise
        self.draw_job(job, b, usage, final=True)
        self.s.timeout(-1)
        self.s.getch()
        self.s.timeout(400)

    def draw_job(self, job, b, usage, final=False):
        s = self.s
        s.erase()
        h, w = s.getmaxyx()
        self.put(0, 0, " turbo7z ", curses.A_REVERSE | curses.A_BOLD)
        self.put(0, 10, f"→ {job.out}", curses.A_BOLD)
        lvl = LEVELS[self.lvl_i]
        self.put(1, 1, f"{self.fmt()} · {b['name']} · {lvl[1]} · {self.threads} Threads · "
                       f"{len(self.marked)} Einträge", curses.A_DIM)
        total = self.sizes.bytes if self.sizes.done else 0
        ok = final and job.ok()
        pct = 100 if ok else job.pct
        bw = max(10, w - 10)
        filled = int(bw * pct / 100)
        self.put(3, 1, "█" * filled, self.col("ok"))
        self.put(3, 1 + filled, "░" * (bw - filled), curses.A_DIM)
        self.put(3, 2 + bw, f"{pct:3d}%", curses.A_BOLD)
        el = (job.t1 or time.monotonic()) - job.t0
        done_b = job.bytes if isinstance(job, TarJob) else (total * pct / 100 if total else 0)
        if ok and total:
            done_b = max(done_b, total)
        try:
            out_sz = os.path.getsize(job.out)
        except OSError:
            out_sz = 0
        y = 5
        if job.current and not final:
            self.put(y, 1, "Datei:   " + job.current)
        elif isinstance(job, SevenJob) and not final and pct == 0:
            where = job.scanning_path()
            self.put(y, 1, "7-Zip liest erst die Dateiliste ein (1 Kern, danach packen alle) … "
                     + (os.path.relpath(where, os.path.dirname(job.out)) if where else ""), self.col("warn"))
        y += 1
        self.put(y, 1, f"Eingabe: {human(done_b)} / " + (human(total) if total else "… wird gezählt"))
        y += 1
        ratio = f"  ({100 * out_sz / done_b:.0f} % der Eingabe)" if done_b else ""
        self.put(y, 1, f"Ausgabe: {human(out_sz)}{ratio}")
        y += 1
        speed = done_b / el if done_b and el > 0.3 else None
        line = f"Zeit:    {clock(el)}"
        if speed:
            line += f"   Tempo: {human(speed)}/s"
            if total and not final and done_b < total:
                line += f"   Rest: ~{clock((total - done_b) / speed)}"
        self.put(y, 1, line)
        y += 1
        if usage is not None:
            cw = max(10, min(40, w - 32))
            k = int(cw * usage)
            self.put(y, 1, "CPU:")
            self.put(y, 10, "█" * k, self.col("acc"))
            self.put(y, 10 + k, "░" * (cw - k), curses.A_DIM)
            self.put(y, 11 + cw, f"{usage * 100:3.0f} % von {os.cpu_count()} Kernen")
        y += 2
        if final:
            if job.cancelled:
                self.put(y, 1, "Abgebrochen – das halbe Archiv wurde gelöscht.", self.col("warn") | curses.A_BOLD)
            elif job.ok():
                self.put(y, 1, f"Fertig in {clock(el)} · {human(out_sz)}"
                               + (f" · {human(done_b / el)}/s" if done_b and el > 0 else ""),
                         self.col("ok") | curses.A_BOLD)
            elif job.warn_only():
                self.put(y, 1, "Fertig mit Warnungen (Dateien während des Packens geändert/nicht lesbar):",
                         self.col("warn") | curses.A_BOLD)
            else:
                self.put(y, 1, "Fehler beim Packen:", self.col("err") | curses.A_BOLD)
            y += 1
            for line in job.err[-max(1, h - y - 2):]:
                self.put(y, 3, line, self.col("err"))
                y += 1
            self.put(h - 1, 0, " Beliebige Taste: zurück zum Browser ".ljust(w - 1), curses.A_REVERSE)
        else:
            for line in job.err[-3:]:
                self.put(y, 3, line, self.col("warn"))
                y += 1
            self.put(h - 1, 0, " c abbrechen ".ljust(w - 1), curses.A_REVERSE)
        s.refresh()


def main():
    p = argparse.ArgumentParser(
        description="Dateien markieren und mit allen CPU-Kernen packen (7z, zip, tar.zst, tar.xz, …).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("\n", 2)[2],
    )
    p.add_argument("start", nargs="?", default=".", help="Startordner (Standard: aktueller Ordner)")
    args = p.parse_args()
    if not os.path.isdir(args.start):
        sys.exit(f"Kein Ordner: {args.start}")
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        sys.exit("turbo7z braucht ein Terminal.")
    locale.setlocale(locale.LC_ALL, "")
    os.environ.setdefault("ESCDELAY", "25")
    try:
        curses.wrapper(lambda scr: UI(scr, args.start).loop())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
