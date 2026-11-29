"""ReBalance of Souls -- the installer's window (2026-11-28).

InstallerWindows.bat finds Git and Python (installing what is missing with winget), then starts this file:

    pythonw installer\\installer_gui.py --git <git.exe> --python <python.exe> --dest <folder>\\BROS-Patch
                                       --repo <patch URL> --bat <InstallerWindows.bat>

THE STEPS (each one can run again: a second run repairs and updates in place, and resumes a download)
---------
1. Check this PC       Git, Python, Windows; the folder (inside a ZIP, inside OneDrive, too long, writable); free
                       disk space; GitHub reachable; the newest release with the patch's files.
2. The history         git init + origin (a partial clone: files on demand), then `git fetch --filter=blob:none`:
                       about 1 MB, the commits and folders only. A folder from an older installer keeps its files
                       and settings; a folder that is not a git download becomes one in place.
3. The files           every file the patch's commit needs and the folder lacks: from the newest GitHub release first
                       (release_files.py: GitHub's download network, byte ranges four at a time, a dropped request
                       resumed where it stopped), then whatever the release lacks from git in batches of about
                       16 MB, three at once. Every file that arrives is kept: a later run continues from there.
4. In place            `git checkout -f -B main --track origin/main` -- nothing left to download by then.
5. The shortcut        "ReBalance of Souls" on the desktop: python.exe on the launcher.

DEBUGGING
---------
Everything is written to %LOCALAPPDATA%\\BROS Launcher\\logs\\installer.log (the run before: installer.1.log):
every command, its exit code and the end of its output, the download's sources, sizes and speeds. "Copy report"
puts a summary on the clipboard to paste into Discord -- the PC, Git, Python, the folder, disk, GitHub, the release,
the downloads, the steps, the error with a hint in plain words, the log's last lines -- with the Windows user's
folder written as %USERPROFILE%. The same text is saved as installer-report.txt beside the log.

    python installer_gui.py --headless ...      the same steps with no window (progress on stdout)
    python installer_gui.py --check-only ...    step 1 and the report, nothing installed

Python 3.8 (the players' Windows Python) is the floor; nothing outside the standard library. release_files.py is
launcher/release_files.py of the patch, copied beside this file.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import platform
import queue
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
try:
    import release_files
except Exception:                       # the installer still works without it: git brings every file
    release_files = None

VERSION = "2026-11-28"
REPO_URL = "https://github.com/reBalance-Of-Souls/BROS-Patch.git"
LAUNCHER = "Bleach Rebirth of Souls Community Patch.py"
ICON = os.path.join("ressources", "pimplin.ico")
FRESH_FILES_GB = 7.6                    # what a new install writes, for the disk check before the sizes are known
# A request slower than 1 KB/s for a whole minute counts as dropped: it is retried, not waited on forever.
NET = ["-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=60"]
_BATCH_CFG = ["-c", "fetch.negotiationAlgorithm=noop", "-c", "gc.auto=0", "-c", "maintenance.auto=false",
              "-c", "fetch.unpackLimit=1"]
BATCH_BYTES = 16 * 1024 * 1024
BATCH_FILES = 200
BATCH_WORKERS = 3
MAX_FAILS = 12
UNKNOWN_SIZE = 1 << 20
_NO_WINDOW = {"creationflags": subprocess.CREATE_NO_WINDOW} if hasattr(subprocess, "CREATE_NO_WINDOW") else {}

STEPS = [("check", "Check this PC"),
         ("history", "Download the patch's history"),
         ("files", "Download the patch's files"),
         ("place", "Put the files in place"),
         ("shortcut", "Desktop shortcut")]

# The launcher's palette (update_window.py)
BG = "#1c0e23"
PANEL = "#2a1734"
BORDER = "#43284f"
TEXT = "#efe1f4"
MUTED = "#b79bc4"
GOLD = "#e3b34f"
GOLD_HOVER = "#f0c66a"
BTN_BG = "#3a2144"
BTN_HOVER = "#4c2c59"
OK_GREEN = "#7fd796"
BAD_RED = "#ff7a7a"
WARN = "#f2b45a"


class Cancelled(Exception):
    pass


class Failed(Exception):
    """A step that cannot go on: what happened (one line) and git's or Windows' own words."""

    def __init__(self, what, detail=""):
        Exception.__init__(self, what)
        self.what = what
        self.detail = detail or ""


# ------------------------------------------------------------------------------------------------ the record
def log_dir():
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "BROS Launcher", "logs")


class Log(object):
    """installer.log (the run before kept as installer.1.log), and the lines for the window."""

    def __init__(self, path=None):
        self.lock = threading.Lock()
        self.lines = collections.deque(maxlen=5000)
        self.q = queue.Queue()
        self.path = path or os.path.join(log_dir(), "installer.log")
        self.f = None
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            if os.path.exists(self.path):
                os.replace(self.path, self.path[:-4] + ".1.log")
            self.f = open(self.path, "w", encoding="utf-8", errors="replace")
        except OSError:
            self.f = None

    def __call__(self, msg):
        self.write(msg)

    def write(self, msg):
        for ln in str(msg).rstrip("\n").split("\n"):
            line = "%s %s" % (time.strftime("%H:%M:%S"), ln)
            with self.lock:
                self.lines.append(line)
                if self.f:
                    try:
                        self.f.write(line + "\n")
                        self.f.flush()
                    except OSError:
                        pass
            self.q.put(line)

    def tail(self, n):
        with self.lock:
            return list(self.lines)[-n:]


class Report(object):
    """What the window shows, written by the steps under one lock. Its set() / cancel are what release_files.fetch
    reports to (the same as the launcher's update window)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.cancel = threading.Event()
        self.phase, self.detail, self.done, self.total, self.cancellable = "", "", 0.0, 0.0, False
        self.bytes_mode = False
        self.steps = collections.OrderedDict((k, ["wait", ""]) for k, _t in STEPS)
        self.procs = set()
        self.samples = collections.deque(maxlen=200)

    def set(self, phase=None, detail=None, done=None, total=None, cancellable=None):
        with self.lock:
            if phase is not None:
                self.phase = phase
            if detail is not None:
                self.detail = detail
            if total is not None:
                self.total = float(total)
            if done is not None:
                self.done = float(done)
                now = time.monotonic()
                if not self.samples or now - self.samples[-1][0] >= 0.25:
                    self.samples.append((now, self.done))
            if cancellable is not None:
                self.cancellable = cancellable

    def start_bar(self, phase, total=0, bytes_mode=False, detail=""):
        with self.lock:
            self.phase, self.detail, self.done, self.total = phase, detail, 0.0, float(total)
            self.bytes_mode = bytes_mode
            self.samples.clear()

    def snapshot(self):
        with self.lock:
            return (self.phase, self.detail, self.done, self.total, self.cancellable, self.bytes_mode,
                    [(k, s[0], s[1]) for k, s in self.steps.items()])

    def step(self, key, state, note=None):
        with self.lock:
            self.steps[key][0] = state
            if note is not None:
                self.steps[key][1] = note

    def speed(self):
        """Bytes (or files) a second over the last ten seconds, or None."""
        with self.lock:
            s = list(self.samples)
        if len(s) < 2:
            return None
        now = s[-1][0]
        old = [x for x in s if now - x[0] <= 10.0] or s
        t0, d0 = old[0]
        t1, d1 = s[-1]
        if t1 - t0 < 1.0 or d1 < d0:
            return None
        return (d1 - d0) / (t1 - t0)

    def add_proc(self, p):
        with self.lock:
            self.procs.add(p)
        if self.cancel.is_set():
            _terminate(p)

    def drop_proc(self, p):
        with self.lock:
            self.procs.discard(p)

    def request_cancel(self):
        self.cancel.set()
        with self.lock:
            running = list(self.procs)
        for p in running:
            _terminate(p)


def _terminate(p):
    try:
        if p.poll() is None:
            p.terminate()
    except Exception:
        pass


# ------------------------------------------------------------------------------------------------ small helpers
def mb(n):
    return "%.1f" % (n / 1e6) if n < 1e8 else "{:,.0f}".format(n / 1e6)


def gb(n):
    return "%.1f GB" % (n / 1e9) if n >= 1e8 else "%s MB" % mb(n)


def duration(s):
    s = int(max(0, s))
    if s < 60:
        return "%d s" % s
    if s < 3600:
        return "%d min %02d s" % (s // 60, s % 60)
    return "%d h %02d min" % (s // 3600, (s % 3600) // 60)


def eta_words(s):
    if s < 60:
        return "less than a minute left"
    if s < 3600:
        return "about %d min left" % max(1, round(s / 60))
    return "about %d h %02d min left" % (s // 3600, (s % 3600) // 60)


def github_slug(url):
    m = re.search(r"github\.com[/:]([^/]+)/([^/]+?)(?:\.git)?/?$", url or "")
    return (m.group(1), m.group(2)) if m else None


def find_git():
    """git.exe as the batch file looks for it: the PATH, then where Git's installer puts it (ProgramW6432 first: a
    32-bit Python's ProgramFiles is the x86 folder)."""
    found = shutil.which("git")
    if found:
        return found
    for base in (os.environ.get("ProgramW6432"), os.environ.get("ProgramFiles"), os.environ.get("LOCALAPPDATA") and
                 os.path.join(os.environ["LOCALAPPDATA"], "Programs"), os.environ.get("ProgramFiles(x86)")):
        if base:
            p = os.path.join(base, "Git", "cmd", "git.exe")
            if os.path.exists(p):
                return p
    return "git"


def put_git_on_path(git):
    """git.exe's folder first on this process's PATH when "git" by name is not found there (2026-11-29). The window
    runs git by its full path, but release_files.py runs "git" by name (index-pack), and a Git the batch file has
    just installed is on the PATH of new windows only. Never raises."""
    try:
        if git and os.path.isabs(git) and os.path.isfile(git) and not shutil.which("git"):
            os.environ["PATH"] = os.path.dirname(git) + os.pathsep + os.environ.get("PATH", "")
    except Exception:
        pass


def console_python():
    """python.exe for the shortcut (the launcher shows its console when something goes wrong)."""
    exe = sys.executable
    d, n = os.path.split(exe)
    if n.lower() == "pythonw.exe" and os.path.exists(os.path.join(d, "python.exe")):
        return os.path.join(d, "python.exe")
    return exe


def mask(text):
    """The Windows user's own folder and name out of a text meant for others."""
    home = os.path.expanduser("~")
    out = text
    if home and len(home) > 3:
        for h in {home, home.replace("\\", "/")}:
            out = re.sub(re.escape(h), "%USERPROFILE%", out, flags=re.I)
    user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    if len(user) >= 3:
        out = re.sub(r"(?<![\w])%s(?![\w])" % re.escape(user), "<user>", out, flags=re.I)
    return out


HINTS = [
    (r"inside the zip|temp1_|\\rar\$|\\7zo",
     "The installer is running from inside the ZIP file. Extract the ZIP first (right-click it, Extract All...), "
     "then run InstallerWindows.bat from the extracted folder."),
    (r"no space left|not enough (free )?(disk )?space|disk is full|there is not enough space",
     "The disk is full. Free some space on it, or choose a folder on another drive."),
    (r"filename too long|path too long",
     "A path is too long for Windows. Choose a shorter folder, such as C:\\Games."),
    (r"index\.lock|\.lock': file exists|another git process",
     "Another program is using the patch folder: close the launcher and any other installer, then press Try again."),
    (r"permission denied|access is denied|unable to create|could not lock config|operation not permitted|"
     r"cannot write|read-only",
     "Windows refused to write into the folder. Choose a folder you own, such as C:\\Games (not Program Files, not "
     "OneDrive); an antivirus may also be blocking it."),
    (r"dubious ownership|safe\.directory",
     "The folder belongs to another Windows user (made as administrator, for one). Choose another folder."),
    (r"certificate|issuer|self.signed|sec_e_untrusted_root|ssl certificate",
     "A secure connection to GitHub could not be made: something on the PC (an antivirus' web shield, a company "
     "proxy) is checking the connection in between, or the PC's date and time are wrong. Pause the web shield for "
     "the installation, or check the clock."),
    (r"could not resolve host|getaddrinfo|name or service not known|no such host|failed to connect|"
     r"couldn't connect|connection refused|network is unreachable|urlopen error|could not reach",
     "Your PC could not reach GitHub. Check the internet connection; if it works for other sites, a VPN, a firewall "
     "or an antivirus may be blocking GitHub."),
    (r"early eof|unexpected disconnect|connection reset|connection was reset|timed out|timeout|the connection "
     r"dropped|crawled|rpc failed|failed \d+ times in a row|remote end hung up|incomplete|http/2 stream|ssl_read|"
     r"recv failure|schannel",
     "The connection to GitHub kept dropping. Everything that arrived is kept: press Try again to continue where it "
     "stopped."),
]


def hint_for(text):
    t = (text or "").lower()
    for pat, words in HINTS:
        if re.search(pat, t):
            return words
    return ("Press Copy report and paste it in the patch's Discord: it says what happened, without your Windows "
            "user name.")


# ------------------------------------------------------------------------------------------------ the steps
class Engine(object):
    def __init__(self, dest, repo=REPO_URL, git=None, python=None, report=None, log=None, shortcut=True,
                 shortcut_dir=None):
        self.dest = os.path.abspath(dest)
        self.repo = repo
        self.git = git or find_git()
        put_git_on_path(self.git)
        self.python = python or console_python()
        self.report = report or Report()
        self.log = log or Log()
        self.shortcut_wanted = shortcut
        self.shortcut_dir = shortcut_dir
        self.diag = collections.OrderedDict()
        self.warnings = []              # from the check, shown before installing
        self.notes = []                 # from the install, shown at the end
        self.stats = collections.OrderedDict()
        self.release = None
        self.target = None
        self.failure = None             # (step title, what, detail, hint)
        self.result = None              # "ok" | "failed" | "cancelled"

    # ---- git
    def git_run(self, args, here=True, feed=None, timeout=None, data=None, quiet=False):
        """git [-C dest] args -> (exit code, stdout, stderr). feed(piece) gets stderr as it arrives (split at CR and
        LF, for git's progress lines). Raises Cancelled when Cancel stopped it."""
        cmd = [self.git] + (["-C", self.dest] if here else []) + ["-c", "core.longpaths=true",
                                                                  "-c", "safe.directory=*"] + list(args)
        if not quiet:
            self.log("$ git " + " ".join(_q(a) for a in args))
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"           # never a password prompt on a hidden console
        env.setdefault("LC_ALL", "C")
        t0 = time.monotonic()
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, **_NO_WINDOW)
        except OSError as e:
            raise Failed("Git could not be started (%s)" % self.git, str(e))
        self.report.add_proc(p)
        out_chunks = []

        def drain():
            for c in iter(lambda: p.stdout.read(65536), b""):
                out_chunks.append(c)
        t = threading.Thread(target=drain, daemon=True)
        t.start()
        if data is not None:
            def feed_in():
                try:
                    p.stdin.write(data)
                    p.stdin.close()
                except OSError:
                    pass
            threading.Thread(target=feed_in, daemon=True).start()
        err_chunks, buf = [], b""
        timer = None
        if timeout:
            timer = threading.Timer(timeout, lambda: _terminate(p))
            timer.start()
        try:
            while True:
                c = p.stderr.read1(4096) if hasattr(p.stderr, "read1") else p.stderr.read(1)
                if not c:
                    break
                err_chunks.append(c)
                buf += c
                parts = re.split(rb"[\r\n]", buf)
                buf = parts.pop()
                if feed:
                    for piece in parts:
                        if piece.strip():
                            feed(_dec(piece))
            rc = p.wait()
            t.join(10)
        finally:
            if timer:
                timer.cancel()
            self.report.drop_proc(p)
        if self.report.cancel.is_set():
            raise Cancelled()
        out = _dec(b"".join(out_chunks))
        err = _dec(b"".join(err_chunks))
        err = "\n".join(seg.split("\r")[-1] for seg in err.split("\n")).strip()
        if not quiet:
            took = time.monotonic() - t0
            tail = "\n".join(err.splitlines()[-6:])
            self.log("  exit %d in %.1f s%s" % (rc, took, ("\n  " + tail.replace("\n", "\n  ")) if tail and rc else ""))
        return rc, out, err

    def must(self, args, what, **kw):
        rc, out, err = self.git_run(args, **kw)
        if rc:
            raise Failed(what, err or out or "git exited with %d" % rc)
        return out

    def rev(self, ref):
        rc, out, _e = self.git_run(["rev-parse", "--verify", "--quiet", ref], quiet=True)
        return out.strip() if rc == 0 and out.strip() else None

    def missing_files(self, commit):
        rc, out, err = self.git_run(["rev-list", "--objects", "--missing=print", "--no-walk", commit], quiet=True)
        if rc:
            raise Failed("git could not list the patch's files", err)
        return [ln[1:].strip() for ln in out.splitlines() if ln.startswith("?") and len(ln.strip()) > 1]

    # ---- 1. this PC
    def check(self, network=True):
        r, d = self.report, self.diag
        r.step("check", "run")
        r.start_bar("Checking this PC")
        self.warnings = []
        d["installer"] = VERSION
        d["windows"] = platform.platform()
        d["python"] = "%s %d-bit (%s)" % (platform.python_version(), struct.calcsize("P") * 8, self.python)
        rc, out, err = self.git_run(["--version"], here=False)
        if rc:
            raise Failed("Git does not run", err or out)
        d["git"] = "%s (%s)" % (out.strip(), self.git)
        low = self.dest.lower()
        if re.search(r"\\temp1_|\\rar\$|\\7zo", low):
            raise Failed("The installer is running from inside the ZIP file", self.dest)
        if "onedrive" in low:
            self.warnings.append("This folder is inside OneDrive, which would upload the whole patch (about 7 GB) "
                                 "to your OneDrive. A folder such as C:\\Games is a better place.")
        if len(self.dest) > 120:
            self.warnings.append("This folder's path is long (%d characters). A shorter one, such as "
                                 "C:\\Games\\BROS-Patch, avoids trouble with long file names." % len(self.dest))
        git_dir = os.path.join(self.dest, ".git")
        if os.path.isdir(git_dir):
            head = self.rev("HEAD")
            d["folder"] = "%s (a git download, %s)" % (self.dest, head[:10] if head else "no commit yet")
            self._stale_locks(git_dir)
        elif os.path.isdir(self.dest):
            d["folder"] = "%s (there, not a git download: it becomes one in place)" % self.dest
        else:
            d["folder"] = "%s (new)" % self.dest
        probe = self.dest if os.path.isdir(self.dest) else os.path.dirname(self.dest)
        try:
            os.makedirs(probe, exist_ok=True)
            tmp = os.path.join(probe, ".bros_write_test_%d" % os.getpid())
            with open(tmp, "wb") as f:
                f.write(b"x")
            os.remove(tmp)
        except OSError as e:
            raise Failed("Windows does not let the installer write into this folder", "%s: %s" % (probe, e))
        try:
            du = shutil.disk_usage(probe)
            d["disk"] = "%s free of %s" % (gb(du.free), gb(du.total))
            self.free = du.free
        except OSError:
            self.free = None
        if not network:
            r.step("check", "ok", self._check_note())
            return
        t0 = time.monotonic()
        rc, out, err = self.git_run(NET + ["ls-remote", "--heads", self.repo, "main"], here=False, timeout=90)
        if rc or not out.strip():
            d["github"] = "not reachable"
            raise Failed("Your PC could not reach the patch on GitHub", err or out or "no answer")
        self.remote_head = out.split()[0]
        d["github"] = "reachable (%.1f s); the patch is at %s" % (time.monotonic() - t0, self.remote_head[:10])
        self.release = None
        if release_files is not None and github_slug(self.repo):
            try:
                self.release = release_files.find_release(slug=github_slug(self.repo))
                n = sum(e.csize for e in self.release.by_oid.values())
                d["release"] = "%s (commit %s, %d files, %s)" % (self.release.tag, self.release.commit[:10],
                                                                 len(self.release.by_oid), gb(n))
            except Exception as e:
                d["release"] = "none (%s)" % e
        else:
            d["release"] = "not used (%s)" % ("release_files.py missing" if release_files is None else "not GitHub")
        if self.free is not None:
            need = self.download_estimate() + FRESH_FILES_GB * 1e9 if not os.path.isdir(git_dir) else 0
            if need and self.free < need:
                self.warnings.append("This disk has %s free; a new install needs about %s." % (gb(self.free),
                                                                                              gb(need)))
        for w in self.warnings:
            self.log("warning: " + w)
        r.step("check", "ok", self._check_note())

    def _check_note(self):
        g = re.search(r"git version ([\d.]+)", self.diag.get("git", ""))
        bits = ["Git %s" % (g.group(1) if g else "?"), "Python %s" % platform.python_version()]
        if self.diag.get("disk"):
            bits.append(self.diag["disk"].split(" of ")[0])
        return ", ".join(bits)

    def download_estimate(self):
        """Bytes a new install downloads: the release's files (compressed), or about 5 GB from git."""
        if self.release is not None:
            return sum(e.csize for e in self.release.by_oid.values())
        return 5.0e9

    def _stale_locks(self, git_dir):
        """Lock files a git that was stopped halfway left behind (git refuses to start while they are there)."""
        for name in ("index.lock", "shallow.lock", "config.lock", "HEAD.lock", os.path.join("objects", "info",
                                                                                           "commit-graphs.lock")):
            p = os.path.join(git_dir, name)
            try:
                if os.path.exists(p) and time.time() - os.path.getmtime(p) > 300 and not _git_running():
                    os.remove(p)
                    self.log("removed a stale lock file left by an earlier git: .git\\%s" % name)
            except OSError as e:
                self.log("a stale lock file could not be removed: %s (%s)" % (p, e))

    # ---- 2. the history
    def history(self):
        r = self.report
        r.step("history", "run")
        r.start_bar("Downloading the patch's history")
        r.set(cancellable=True)
        new = not os.path.isdir(os.path.join(self.dest, ".git"))
        if new:
            os.makedirs(self.dest, exist_ok=True)
            if self.git_run(["init", "-q", "-b", "main"])[0]:
                self.must(["init", "-q"], "git could not make the patch folder")
        self.must(["config", "core.longpaths", "true"], "git could not set up the patch folder")
        rc, out, _e = self.git_run(["remote", "get-url", "origin"], quiet=True)
        if rc:
            self.must(["remote", "add", "origin", self.repo], "git could not set up the patch folder")
        elif out.strip() != self.repo:
            self.log("origin was %s" % out.strip())
            self.must(["remote", "set-url", "origin", self.repo], "git could not set up the patch folder")
        # A partial clone: the files are fetched on their own (step 3), as `clone --filter=blob:none` sets it up.
        self.must(["config", "remote.origin.promisor", "true"], "git could not set up the patch folder")
        self.must(["config", "remote.origin.partialclonefilter", "blob:none"], "git could not set up the patch folder")
        t0 = time.monotonic()
        self.must(NET + ["-c", "fetch.unpackLimit=1", "fetch", "--filter=blob:none", "--progress", "--no-tags",
                         "origin", "+refs/heads/main:refs/remotes/origin/main"],
                  "The patch's history did not download", feed=self._git_progress())
        self.target = self.rev("refs/remotes/origin/main^{commit}")
        if not self.target:
            raise Failed("The patch has no main branch", "refs/remotes/origin/main")
        self.stats["history"] = "%.1f s" % (time.monotonic() - t0)
        r.step("history", "ok", "commit %s" % self.target[:10])

    def _git_progress(self):
        r = self.report
        state = {"mb": ""}

        def feed(piece):
            m = re.search(r"(Receiving objects|Resolving deltas|Updating files):\s+(\d+)% \((\d+)/(\d+)\)(.*)", piece)
            if not m:
                if piece.startswith("remote:"):
                    r.set(detail="The server is preparing the download")
                return
            done, total = int(m.group(3)), int(m.group(4))
            size = re.search(r"([\d.]+ [KMG]iB)( \| ([\d.]+ [KMG]iB/s))?", m.group(5))
            if size:
                state["mb"] = size.group(1) + ("  ·  " + size.group(3) if size.group(3) else "")
            what = {"Receiving objects": "objects received", "Resolving deltas": "unpacked",
                    "Updating files": "files in place"}[m.group(1)]
            r.set(done=done, total=total, detail="%d of %d %s%s" % (done, total, what, ("  ·  " + state["mb"]) if
                                                                     state["mb"] and m.group(1) != "Updating files"
                                                                     else ""))
        return feed

    # ---- 3. the files
    def files(self):
        r = self.report
        r.step("files", "run")
        r.start_bar("Downloading the patch's files")
        r.set(cancellable=True)
        missing = self.missing_files(self.target)
        self.n_files = len(set(missing))
        if not missing:
            r.step("files", "ok", "all files were already here")
            self.log("all of the patch's files are already here")
            return
        rel = self.release
        in_rel = [o for o in dict.fromkeys(missing) if rel is not None and o in rel.by_oid]
        self.log("%d files to download; the release %s has %d of them" % (len(set(missing)), rel.tag if rel else
                                                                          "(none)", len(in_rel)))
        sizes = {}
        if len(in_rel) < len(set(missing)):
            sizes = self.api_sizes(self.target)
        if rel is not None:
            for o in in_rel:
                sizes[o] = rel.by_oid[o].size
        self._disk_check(missing, sizes)
        if in_rel:
            t0 = time.monotonic()
            with self.report.lock:
                self.report.bytes_mode = True
            got = set()
            try:
                got = release_files.fetch(self.dest, missing, prog=r, release=rel, log=self.log,
                                          phase="Downloading the patch's files")
            except release_files.Cancelled:
                raise Cancelled()
            except release_files.DiskFull as e:
                raise Failed("There is not enough free disk space", str(e))
            except Exception as e:
                self.log("the release download stopped (%s: %s); git brings the files" % (type(e).__name__, e))
            took = time.monotonic() - t0
            nbytes = sum(rel.by_oid[o].csize for o in got if o in rel.by_oid)
            self.stats["release"] = "%d files, %s in %s (%s/s)" % (len(got), gb(nbytes), duration(took),
                                                                   gb(nbytes / max(took, 0.1)))
            self.log("from the release: " + self.stats["release"])
            missing = self.missing_files(self.target)
        if missing:
            self.batches(missing, sizes)
            missing = self.missing_files(self.target)
            if missing:
                raise Failed("%d of the patch's files are still missing" % len(missing), "")
        # One index over the packs keeps git fast; git's automatic repack (which would rewrite the whole patch
        # in the background once there are 50 packs) is switched off for this folder.
        self.git_run(["config", "gc.autoPackLimit", "0"], quiet=True)
        self.git_run(["multi-pack-index", "write"], timeout=900)
        r.step("files", "ok", "%d files" % self.n_files)

    def api_sizes(self, commit):
        """{file id: size} from GitHub's API (one request), or {} -- the batches then count files."""
        slug = github_slug(self.repo)
        tree = self.rev(commit + "^{tree}")
        if not slug or not tree:
            return {}
        try:
            import urllib.request
            req = urllib.request.Request("https://api.github.com/repos/%s/%s/git/trees/%s?recursive=1"
                                         % (slug[0], slug[1], tree),
                                         headers={"User-Agent": "BROS-installer", "Accept":
                                                  "application/vnd.github+json"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return {e["sha"]: int(e.get("size") or 0) for e in data.get("tree", []) if e.get("type") == "blob"}
        except Exception as e:
            self.log("file sizes from GitHub's API: none (%s)" % e)
            return {}

    def _disk_check(self, missing, sizes):
        try:
            free = shutil.disk_usage(self.dest).free
        except OSError:
            return
        rel = self.release
        down = sum(rel.by_oid[o].csize if rel is not None and o in rel.by_oid else sizes.get(o, UNKNOWN_SIZE)
                   for o in set(missing))
        files = sum(sizes.get(o, UNKNOWN_SIZE) for o in set(missing))
        self.log("disk: %s free; the download is about %s and the files about %s" % (gb(free), gb(down), gb(files)))
        if free < down + 256e6:
            raise Failed("There is not enough free disk space",
                         "The download needs about %s on this disk and %s are free." % (gb(down + 256e6), gb(free)))
        if free < down + files + 256e6:
            self.log("warning: the disk may fill up when the files are put in place (%s free, about %s needed)"
                     % (gb(free), gb(down + files)))

    def batches(self, oids, sizes):
        """git fetch origin --stdin in batches -- the launcher's THE FILES, IN BATCHES (update_window.py)."""
        r = self.report
        queue_ = collections.deque(_make_batches(oids, sizes))
        total_n = len(oids)
        total_b = sum(sizes.get(o, UNKNOWN_SIZE) for o in oids)
        known = bool(sizes)
        st = {"bytes": 0, "files": 0, "fails": 0, "err": "", "stop": False}
        lock = threading.Lock()
        t0 = time.monotonic()
        r.start_bar("Downloading the patch's files (from git)", total=total_b if known else total_n,
                    bytes_mode=known)
        r.set(cancellable=True)
        self.log("from git: %d files in %d requests" % (total_n, len(queue_)))

        def report():
            if known:
                r.set(done=st["bytes"], detail="%s of %s MB" % (mb(st["bytes"]), mb(total_b)))
            else:
                r.set(done=st["files"], detail="%d of %d files" % (st["files"], total_n))

        def worker():
            while True:
                with lock:
                    if st["stop"] or r.cancel.is_set() or not queue_:
                        return
                    batch = queue_.popleft()
                try:
                    rc, _o, err = self.git_run(NET + _BATCH_CFG + ["fetch", "origin", "--no-tags",
                                                                   "--recurse-submodules=no", "--filter=blob:none",
                                                                   "--stdin"],
                                               data="".join(o + "\n" for o in batch).encode("ascii"), quiet=True)
                except Cancelled:
                    return
                with lock:
                    if rc == 0:
                        st["files"] += len(batch)
                        st["bytes"] += sum(sizes.get(o, UNKNOWN_SIZE) for o in batch)
                        st["fails"] = 0
                        report()
                        continue
                    st["fails"] += 1
                    st["err"] = err
                    fails = st["fails"]
                    if fails >= MAX_FAILS:
                        st["stop"] = True
                        return
                    if len(batch) > 1:
                        h = len(batch) // 2
                        queue_.appendleft(batch[h:])
                        queue_.appendleft(batch[:h])
                    else:
                        queue_.appendleft(batch)
                self.log("a request of %d file(s) failed (%d in a row): %s" % (len(batch), fails,
                                                                             (err.strip().splitlines() or ["?"])[-1]))
                r.set(detail="The connection dropped; trying again (%d of %d)..." % (fails, MAX_FAILS))
                r.cancel.wait(min(60, 5 * fails))

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(max(1, min(BATCH_WORKERS,
                                                                                          len(queue_))))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if r.cancel.is_set():
            raise Cancelled()
        took = time.monotonic() - t0
        self.stats["git"] = "%d files, %s in %s" % (st["files"], gb(st["bytes"]) if known else "?", duration(took))
        self.log("from git: " + self.stats["git"])
        if st["stop"]:
            raise Failed("The download failed %d times in a row" % st["fails"],
                         "%d of %d files arrived and are kept: the next run goes on from there.\n%s"
                         % (st["files"], total_n, st["err"].strip()[-1500:]))

    # ---- 4. in place
    def place(self):
        r = self.report
        r.step("place", "run")
        r.start_bar("Putting the files in place")
        r.set(cancellable=False)
        self.must(["checkout", "--progress", "-f", "-B", "main", "--track", "origin/main"],
                  "git could not put the files in place", feed=self._git_progress())
        self.git_run(["branch", "-q", "--set-upstream-to=origin/main"], quiet=True)
        # The launcher runs git without this installer's safe.directory: a folder git calls "dubious" (made by
        # another Windows user) has to be trusted once, as git itself suggests.
        p = subprocess.run([self.git, "-C", self.dest, "rev-parse", "HEAD"], capture_output=True, **_NO_WINDOW)
        if p.returncode and b"dubious ownership" in p.stderr:
            self.git_run(["config", "--global", "--add", "safe.directory", self.dest.replace("\\", "/")], here=False)
        launcher = os.path.join(self.dest, LAUNCHER)
        if not os.path.exists(launcher):
            raise Failed("The launcher is not in the patch folder", launcher)
        rc, out, _e = self.git_run(["log", "-1", "--format=%h %cd", "--date=short"], quiet=True)
        self.diag["installed"] = out.strip()
        r.step("place", "ok", "patch %s" % out.strip())

    # ---- 5. the shortcut
    def shortcut(self):
        r = self.report
        if not self.shortcut_wanted or sys.platform != "win32":
            r.step("shortcut", "skip", "not made" if sys.platform == "win32" else "Windows only")
            return
        r.step("shortcut", "run")
        r.start_bar("Making the desktop shortcut")
        folder = self.shortcut_dir or desktop_dir()
        lnk = os.path.join(folder, "ReBalance of Souls.lnk")
        ps = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0",
                          "powershell.exe")
        env = dict(os.environ, BROS_LNK=lnk, BROS_PY=self.python, BROS_LAUNCHER=os.path.join(self.dest, LAUNCHER),
                   BROS_DEST=self.dest, BROS_ICON=os.path.join(self.dest, ICON))
        script = ("$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:BROS_LNK); "
                  "$s.TargetPath = $env:BROS_PY; $s.Arguments = [char]34 + $env:BROS_LAUNCHER + [char]34; "
                  "$s.WorkingDirectory = $env:BROS_DEST; $s.IconLocation = $env:BROS_ICON; $s.Save()")
        self.log("shortcut: %s -> %s" % (lnk, self.python))
        p = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, env=env,
                           **_NO_WINDOW)
        if p.returncode or not os.path.exists(lnk):
            self.log("the shortcut could not be made: %s" % _dec(p.stderr).strip()[-500:])
            r.step("shortcut", "fail", "not made: start the launcher from the patch folder")
            self.notes.append('The desktop shortcut could not be made. Start the launcher by double-clicking '
                              '"%s" in the patch folder.' % LAUNCHER)
            return
        r.step("shortcut", "ok", '"ReBalance of Souls" on the desktop')

    # ---- all of them
    def run(self):
        self.failure, self.result = None, None
        self.notes = []
        r = self.report
        r.cancel.clear()
        for k, _t in STEPS:
            r.step(k, "wait", "")
        self.stats.clear()
        t0 = time.monotonic()
        self.log("ReBalance of Souls installer %s: %s from %s" % (VERSION, self.dest, self.repo))
        titles = dict(STEPS)
        step = None
        try:
            for step, fn in (("check", self.check), ("history", self.history), ("files", self.files),
                             ("place", self.place), ("shortcut", self.shortcut)):
                fn()
            self.result = "ok"
            self.log("installed in %s" % duration(time.monotonic() - t0))
        except Cancelled:
            self.result = "cancelled"
            r.step(step, "fail", "cancelled")
            self.log("cancelled during: %s" % titles.get(step, step))
        except Failed as e:
            self.result = "failed"
            r.step(step, "fail", e.what)
            self.failure = (titles.get(step, step), e.what, e.detail, hint_for(e.what + "\n" + e.detail))
            self.log("FAILED during %s: %s\n%s" % (titles.get(step, step), e.what, e.detail))
        except Exception as e:
            self.result = "failed"
            r.step(step, "fail", "an error in the installer")
            self.failure = (titles.get(step, step), "An error in the installer: %s: %s" % (type(e).__name__, e),
                            traceback.format_exc(), hint_for(str(e)))
            self.log("FAILED during %s:\n%s" % (titles.get(step, step), traceback.format_exc()))
        finally:
            r.set(cancellable=False)
        self.save_report()
        return self.result

    def report_text(self, lines=40):
        out = ["ReBalance of Souls installer report -- %s (installer %s)" % (time.strftime("%Y-%m-%d %H:%M"),
                                                                            VERSION)]
        if self.result == "ok":
            out.append("Result: installed (%s)" % self.diag.get("installed", ""))
        elif self.result == "failed" and self.failure:
            out.append('Result: FAILED at "%s" -- %s' % (self.failure[0], self.failure[1]))
            for ln in self.failure[2].strip().splitlines()[-8:]:
                out.append("    " + ln)
        elif self.result == "cancelled":
            out.append("Result: cancelled")
        else:
            out.append("Result: not run yet")
        for k in ("windows", "python", "git", "folder", "disk", "github", "release", "installed"):
            if k in self.diag:
                out.append("%-9s %s" % (k.capitalize() + ":", self.diag[k]))
        for k, v in self.stats.items():
            out.append("%-9s %s" % ((k.capitalize() + ":"), v))
        snap = self.report.snapshot()
        out.append("Steps:    " + "; ".join("%s %s%s" % (dict(STEPS)[k], s, (" (%s)" % n) if n else "")
                                            for k, s, n in snap[6]))
        for w in self.warnings + self.notes:
            out.append("Warning:  " + w)
        out.append("Log (%s), last %d lines:" % (self.log.path, lines))
        out.extend("    " + ln for ln in self.log.tail(lines))
        return mask("\n".join(out))

    def save_report(self):
        try:
            with open(os.path.join(os.path.dirname(self.log.path), "installer-report.txt"), "w",
                      encoding="utf-8") as f:
                f.write(self.report_text(200) + "\n")
        except OSError:
            pass


def _make_batches(oids, sizes, limit=BATCH_BYTES, max_files=BATCH_FILES):
    batches, cur, cur_bytes = [], [], 0
    for o in oids:
        s = sizes.get(o, UNKNOWN_SIZE)
        if cur and (cur_bytes + s > limit or len(cur) >= max_files):
            batches.append(cur)
            cur, cur_bytes = [], 0
        cur.append(o)
        cur_bytes += s
    if cur:
        batches.append(cur)
    return batches


def _dec(b):
    if isinstance(b, str):
        return b
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        return b.decode("cp1252", "replace")


def _q(a):
    return '"%s"' % a if " " in a else a


def _git_running():
    if sys.platform != "win32":
        return False
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq git.exe", "/NH"], capture_output=True,
                             **_NO_WINDOW).stdout
        return b"git.exe" in out.lower()
    except Exception:
        return True


def desktop_dir():
    if sys.platform == "win32":
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(1024)
            if ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, buf) == 0:     # CSIDL_DESKTOPDIRECTORY
                return buf.value
        except Exception:
            pass
    return os.path.join(os.path.expanduser("~"), "Desktop")


def open_folder(path):
    try:
        if sys.platform == "win32":
            os.startfile(path)
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception:
        pass


# ------------------------------------------------------------------------------------------------ the window
class App(object):
    def __init__(self, engine, bat=None, autostart=False):
        import tkinter as tk
        self.tk = tk
        self.e = engine
        self.bat = bat
        self.worker = None
        self.anim = 0
        self.log_open = False
        self.pre = None
        _dpi_aware()
        self.root = tk.Tk()
        self.root.withdraw()
        self.scale = max(1.0, self.root.winfo_fpixels("1i") / 96.0)
        self.root.title("ReBalance of Souls - installer")
        self.root.configure(bg=BG)
        self.root.resizable(False, False)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        # pythonw has no console: an error inside the window goes to the log instead of nowhere
        self.root.report_callback_exception = lambda typ, val, tb: self.e.log(
            "window error:\n" + "".join(traceback.format_exception(typ, val, tb)).rstrip())
        self.F = "Segoe UI" if sys.platform == "win32" else "DejaVu Sans"
        self.MONO = "Consolas" if sys.platform == "win32" else "DejaVu Sans Mono"
        self.W = int(560 * self.scale)
        outer = tk.Frame(self.root, bg=BG, padx=int(26 * self.scale), pady=int(20 * self.scale))
        outer.pack(fill="both", expand=True)
        head = tk.Frame(outer, bg=BG)
        head.pack(fill="x")
        tk.Label(head, text="ReBalance of Souls", font=(self.F, 17, "bold"), bg=BG, fg=GOLD).pack(side="left")
        tk.Label(head, text="  installer", font=(self.F, 11), bg=BG, fg=MUTED).pack(side="left", pady=(6, 0))
        tk.Frame(outer, bg=BORDER, height=1).pack(fill="x", pady=(10, 14))
        self.body = tk.Frame(outer, bg=BG, width=self.W)
        self.body.pack(fill="both", expand=True)
        self.foot = tk.Frame(outer, bg=BG)
        self.foot.pack(fill="x", pady=(16, 0))
        self.welcome()
        self.root.update_idletasks()
        self._center()
        self.root.deiconify()
        self.poll_id = self.root.after(100, self.poll)
        if autostart:
            self.root.after(300, self.start)

    # ---- pieces
    def clear(self):
        for w in list(self.body.winfo_children()) + list(self.foot.winfo_children()):
            w.destroy()

    def button(self, parent, text, cmd, primary=False, side="right"):
        tk = self.tk
        bg, hov, fg = (GOLD, GOLD_HOVER, "#24122c") if primary else (BTN_BG, BTN_HOVER, TEXT)
        b = tk.Button(parent, text=text, command=cmd, font=(self.F, 10, "bold" if primary else "normal"), bg=bg,
                      fg=fg, activebackground=hov, activeforeground=fg, relief="flat", bd=0,
                      padx=int(16 * self.scale), pady=int(6 * self.scale), cursor="hand2", highlightthickness=0)
        b.bind("<Enter>", lambda _e: b.config(bg=hov) if str(b["state"]) == "normal" else None)
        b.bind("<Leave>", lambda _e: b.config(bg=bg))
        b.pack(side=side, padx=(int(8 * self.scale), 0) if side == "right" else (0, int(8 * self.scale)))
        return b

    def label(self, parent, text, size=10, fg=TEXT, bold=False, wrap=True, **pack):
        tk = self.tk
        lab = tk.Label(parent, text=text, font=(self.F, size, "bold" if bold else "normal"), bg=parent["bg"], fg=fg,
                       justify="left", anchor="w", wraplength=(self.W - int(10 * self.scale)) if wrap else 0)
        lab.pack(fill="x", **pack)
        return lab

    def _center(self):
        r = self.root
        r.update_idletasks()
        w, h = r.winfo_reqwidth(), r.winfo_reqheight()
        r.geometry("+%d+%d" % (max(0, (r.winfo_screenwidth() - w) // 2), max(0, (r.winfo_screenheight() - h) // 3)))

    # ---- screen 1: where, and what this PC has
    def welcome(self):
        tk = self.tk
        self.clear()
        self.screen = "welcome"
        exists = os.path.isdir(os.path.join(self.e.dest, ".git"))
        self.label(self.body, "Repair and update the patch" if exists else "Install the patch", 13, bold=True,
                   pady=(0, 8))
        panel = tk.Frame(self.body, bg=PANEL, padx=int(14 * self.scale), pady=int(12 * self.scale),
                         highlightthickness=1, highlightbackground=BORDER)
        panel.pack(fill="x")
        self.label(panel, "Folder", 9, MUTED)
        row = tk.Frame(panel, bg=PANEL)
        row.pack(fill="x", pady=(2, 8))
        self.lab_dest = tk.Label(row, text=self.e.dest, font=(self.F, 10), bg=PANEL, fg=TEXT, anchor="w",
                                 justify="left", wraplength=self.W - int(150 * self.scale))
        self.lab_dest.pack(side="left", fill="x", expand=True)
        self.btn_change = self.button(row, "Change...", self.change_folder)
        self.btn_change.config(state="disabled")
        self.checks = tk.Frame(panel, bg=PANEL)
        self.checks.pack(fill="x")
        self.label(self.checks, "Checking this PC...", 9, MUTED)
        if exists:
            note = ("The patch is already in this folder: this repairs and updates it in place, downloads only what "
                    "is missing, and keeps your launcher settings.")
        else:
            note = ("The patch is downloaded into this folder. If the connection drops, run the installer again: "
                    "it continues where it stopped.")
        self.label(self.body, note, 9, MUTED, pady=(12, 0))
        self.label(self.body, 'Before your first launch, copy your "BLEACH Rebirth of Souls" game folder somewhere '
                              "safe: the launcher's Repair button restores from it.", 9, MUTED, pady=(6, 0))
        self.btn_go = self.button(self.foot, "Repair / update" if exists else "Install", self.start, primary=True)
        self.button(self.foot, "Close", self.on_close)
        self.button(self.foot, "Copy report", self.copy_report, side="left")
        self.precheck()

    def precheck(self):
        """Step 1 in the background while the first screen is up: its findings fill the panel."""
        self.pre = {"done": False}
        eng = self.e

        def work():
            try:
                eng.check(network=True)
                self.pre["ok"] = True
            except Failed as f:
                self.pre["fail"] = (f.what, f.detail)
            except Exception as ex:
                self.pre["fail"] = ("The check failed: %s" % ex, traceback.format_exc())
            self.pre["done"] = True
        threading.Thread(target=work, daemon=True).start()

    def show_checks(self):
        tk = self.tk
        for w in self.checks.winfo_children():
            w.destroy()
        d = self.e.diag

        def line(ok, text, color=None):
            row = tk.Frame(self.checks, bg=PANEL)
            row.pack(fill="x", pady=1)
            mark, col = {True: (u"\u2713", OK_GREEN), False: (u"\u2717", BAD_RED), None: (u"!", WARN)}[ok]
            tk.Label(row, text=mark, font=(self.F, 10, "bold"), bg=PANEL, fg=color or col, width=2,
                     anchor="w").pack(side="left", anchor="n")
            tk.Label(row, text=text, font=(self.F, 9), bg=PANEL, fg=TEXT, anchor="w", justify="left",
                     wraplength=self.W - int(70 * self.scale)).pack(side="left", fill="x")
        if "fail" in self.pre:
            what, detail = self.pre["fail"]
            line(False, "%s. %s" % (what, hint_for(what + "\n" + detail)))
        g = re.search(r"git version ([\w.]+)", d.get("git", ""))
        if g:
            line(True, "Git %s, Python %s" % (g.group(1), platform.python_version()))
        if d.get("disk"):
            line(True, "%s on this disk" % d["disk"])
        if d.get("github", "").startswith("reachable"):
            line(True, "GitHub reachable")
        rel = self.e.release
        if self.pre.get("ok"):
            exists = os.path.isdir(os.path.join(self.e.dest, ".git"))
            if rel is not None:
                line(True, ("Download: only what is missing, from GitHub's download network" if exists else
                            "Download: about %s, from GitHub's download network" % gb(self.e.download_estimate())))
            else:
                line(True, ("Download: only what is missing" if exists else
                            "Download: about 5 GB from GitHub's git servers"))
        for w in self.e.warnings:
            line(None, w)
        if "fail" in self.pre and self.btn_go is not None:
            self.btn_go.config(text="Try anyway")

    def change_folder(self):
        from tkinter import filedialog
        start = os.path.dirname(self.e.dest)
        picked = filedialog.askdirectory(parent=self.root, initialdir=start if os.path.isdir(start) else None,
                                         title="Where should the patch go?")
        if not picked:
            return
        picked = os.path.abspath(picked)
        if os.path.basename(picked).lower() != "bros-patch" and not os.path.isdir(os.path.join(picked, ".git")):
            picked = os.path.join(picked, "BROS-Patch")
        self.e.dest = picked
        self.welcome()
        self._center()

    # ---- screen 2: the steps
    def start(self):
        if self.worker is not None and self.worker.is_alive():
            return
        if self.pre is not None and not self.pre.get("done"):
            self.root.after(200, self.start)            # the background check first: step 1 runs again anyway
            if self.btn_go is not None:
                self.btn_go.config(text="Checking...", state="disabled")
            return
        tk = self.tk
        self.clear()
        self.screen = "progress"
        self.btn_go = None
        self.label(self.body, "Installing ReBalance of Souls", 13, bold=True, pady=(0, 8))
        steps = tk.Frame(self.body, bg=PANEL, padx=int(14 * self.scale), pady=int(10 * self.scale),
                         highlightthickness=1, highlightbackground=BORDER)
        steps.pack(fill="x")
        self.step_rows = {}
        for k, title in STEPS:
            row = tk.Frame(steps, bg=PANEL)
            row.pack(fill="x", pady=2)
            mark = tk.Label(row, text=u"\u25cb", font=(self.F, 10, "bold"), bg=PANEL, fg=MUTED, width=2, anchor="w")
            mark.pack(side="left")
            name = tk.Label(row, text=title, font=(self.F, 10), bg=PANEL, fg=MUTED, anchor="w")
            name.pack(side="left")
            note = tk.Label(row, text="", font=(self.F, 9), bg=PANEL, fg=MUTED, anchor="e")
            note.pack(side="right")
            self.step_rows[k] = (mark, name, note)
        self.lab_phase = self.label(self.body, "", 10, bold=True, pady=(14, 4))
        self.BW, self.BH = self.W, int(12 * self.scale)
        self.bar = tk.Canvas(self.body, width=self.BW, height=self.BH, bg=PANEL, highlightthickness=1,
                             highlightbackground=BORDER, bd=0)
        self.bar.pack(anchor="w")
        self.fill = self.bar.create_rectangle(0, 0, 0, self.BH, fill=GOLD, width=0)
        row = tk.Frame(self.body, bg=BG)
        row.pack(fill="x", pady=(4, 0))
        self.lab_detail = tk.Label(row, text="", font=(self.F, 9), bg=BG, fg=MUTED, anchor="w")
        self.lab_detail.pack(side="left")
        self.lab_pct = tk.Label(row, text="", font=(self.F, 9), bg=BG, fg=MUTED, anchor="e")
        self.lab_pct.pack(side="right")
        self.log_frame = tk.Frame(self.body, bg=BG)
        self.log_frame.pack(fill="both", expand=True, pady=(10, 0))
        self.btn_log = tk.Button(self.log_frame, text=u"\u25b8 Details", command=self.toggle_log, font=(self.F, 9),
                                 bg=BG, fg=MUTED, activebackground=BG, activeforeground=TEXT, relief="flat", bd=0,
                                 cursor="hand2", highlightthickness=0)
        self.btn_log.pack(anchor="w")
        self.txt = tk.Text(self.log_frame, height=11, bg=PANEL, fg=MUTED, insertbackground=TEXT, relief="flat",
                           font=(self.MONO, 8), wrap="word", highlightthickness=1, highlightbackground=BORDER)
        for ln in self.e.log.tail(400):
            self.txt.insert("end", ln + "\n")
        self.txt.config(state="disabled")
        if self.log_open:
            self.txt.pack(fill="both", expand=True, pady=(4, 0))
        self.btn_cancel = self.button(self.foot, "Cancel", self.cancel)
        self.button(self.foot, "Copy report", self.copy_report, side="left")
        self.button(self.foot, "Open log folder", lambda: open_folder(os.path.dirname(self.e.log.path)), side="left")
        self._center()
        self.worker = threading.Thread(target=self.e.run, daemon=True)
        self.worker.start()

    def toggle_log(self):
        if self.screen != "progress":
            return
        self.log_open = not self.log_open
        if self.log_open:
            self.txt.pack(fill="both", expand=True, pady=(4, 0))
            self.txt.see("end")
        else:
            self.txt.pack_forget()
        self.btn_log.config(text=(u"\u25be Details" if self.log_open else u"\u25b8 Details"))

    def cancel(self):
        snap = self.e.report.snapshot()
        if snap[4]:
            self.e.report.request_cancel()
            self.e.report.set(phase="Stopping...", cancellable=False)

    # ---- screen 3: done, or what went wrong
    def result(self):
        tk = self.tk
        self.clear()
        self.screen = "result"
        e = self.e
        if e.result == "ok":
            self.label(self.body, u"\u2713  ReBalance of Souls is installed", 14, OK_GREEN, bold=True, pady=(0, 10))
            made = dict((k, st) for k, st, _n in e.report.snapshot()[6]).get("shortcut") == "ok"
            how = ('Start the launcher from the "ReBalance of Souls" shortcut on your desktop.' if made else
                   'Start the launcher by double-clicking "%s" in the patch folder.' % LAUNCHER)
            self.label(self.body, how + " It updates itself every time it starts, so there is no need to run this "
                                        "installer again unless something is broken.", 10)
            self.label(self.body, "Patch %s in %s" % (e.diag.get("installed", ""), e.dest), 9, MUTED, pady=(10, 0))
            for w in e.notes:
                self.label(self.body, "!  " + w, 9, WARN, pady=(6, 0))
            self.button(self.foot, "Close", self.close, primary=True)
            self.button(self.foot, "Start the launcher", self.start_launcher)
            self.button(self.foot, "Open the folder", lambda: open_folder(e.dest), side="left")
            return
        if e.result == "cancelled":
            self.label(self.body, "The installation was stopped", 14, WARN, bold=True, pady=(0, 10))
            self.label(self.body, "Everything downloaded so far is kept: Install continues where it stopped.", 10)
        else:
            step, what, detail, hint = e.failure or ("?", "?", "", hint_for(""))
            self.label(self.body, u"\u2717  The installation did not finish", 14, BAD_RED, bold=True, pady=(0, 10))
            self.label(self.body, hint, 10)
            box = tk.Frame(self.body, bg=PANEL, padx=int(12 * self.scale), pady=int(10 * self.scale),
                           highlightthickness=1, highlightbackground=BORDER)
            box.pack(fill="x", pady=(12, 0))
            self.label(box, "%s: %s" % (step, what), 9, TEXT, bold=True)
            last = [ln for ln in detail.strip().splitlines() if ln.strip()][-4:]
            if last:
                self.label(box, mask("\n".join(last)), 8, MUTED, pady=(4, 0))
            self.label(self.body, "Copy report puts what happened on the clipboard, ready to paste in the patch's "
                                  "Discord (your Windows user name is left out).", 9, MUTED, pady=(10, 0))
        self.button(self.foot, "Try again", self.start, primary=True)
        self.button(self.foot, "Close", self.close)
        self.button(self.foot, "Copy report", self.copy_report, side="left")
        self.button(self.foot, "Open log folder", lambda: open_folder(os.path.dirname(e.log.path)), side="left")

    def start_launcher(self):
        try:
            kw = {"creationflags": subprocess.CREATE_NEW_CONSOLE} if hasattr(subprocess, "CREATE_NEW_CONSOLE") else {}
            subprocess.Popen([self.e.python, os.path.join(self.e.dest, LAUNCHER)], cwd=self.e.dest, **kw)
            self.root.after(800, self.close)
        except OSError as ex:
            self.e.log("the launcher could not be started: %s" % ex)

    def copy_report(self):
        text = self.e.report_text()
        self.e.save_report()
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.root.update()
            self.flash("Report copied: paste it in Discord")
        except Exception:
            self.flash("Saved as %s" % os.path.join(os.path.dirname(self.e.log.path), "installer-report.txt"))

    def flash(self, text):
        tk = self.tk
        lab = tk.Label(self.foot, text=text, font=(self.F, 9), bg=BG, fg=OK_GREEN)
        lab.pack(side="left", padx=(4, 0))
        self.root.after(2500, lambda: lab.destroy() if lab.winfo_exists() else None)

    def on_close(self):
        if self.worker is not None and self.worker.is_alive():
            from tkinter import messagebox
            if messagebox.askyesno("ReBalance of Souls - installer", "Stop the installation?\n\nEverything "
                                   "downloaded so far is kept: running the installer again continues from there.",
                                   parent=self.root):
                self.e.report.request_cancel()
                self.closing = True
            return
        self.close()

    def close(self):
        if self.poll_id is not None:
            try:
                self.root.after_cancel(self.poll_id)
            except Exception:
                pass
            self.poll_id = None
        try:
            self.root.destroy()
        except Exception:
            pass

    # ---- the clock
    def poll(self):
        self.poll_id = None
        try:
            self._poll()
        except self.tk.TclError:
            return                                   # the window is gone
        try:
            if self.root.winfo_exists():
                self.poll_id = self.root.after(100, self.poll)
        except self.tk.TclError:
            pass

    def _poll(self):
        if self.screen == "welcome":
            if self.pre is not None and self.pre.get("done") and not self.pre.get("shown"):
                self.pre["shown"] = True
                self.show_checks()
                self.btn_change.config(state="normal")
            return
        if self.screen != "progress":
            return
        phase, detail, done, total, cancellable, bytes_mode, steps = self.e.report.snapshot()
        for k, state, note in steps:
            mark, name, lab = self.step_rows[k]
            sym, col, ncol = {"wait": (u"\u25cb", MUTED, MUTED), "run": (u"\u25cf", GOLD, GOLD),
                              "ok": (u"\u2713", OK_GREEN, TEXT), "fail": (u"\u2717", BAD_RED, BAD_RED),
                              "skip": (u"\u2013", MUTED, MUTED)}[state]
            if state == "run" and (self.anim // 5) % 2:
                col = "#9c7a3a"
            mark.config(text=sym, fg=col)
            name.config(fg=ncol, font=(self.F, 10, "bold" if state == "run" else "normal"))
            lab.config(text=note[:60])
        self.lab_phase.config(text=phase)
        line = detail
        if bytes_mode and total > 0:
            sp = self.e.report.speed()
            if sp and sp > 0:
                line += "  \u00b7  %s/s  \u00b7  %s" % (gb(sp), eta_words((total - done) / sp))
        self.lab_detail.config(text=line)
        self.anim += 1
        if total > 0:
            f = max(0.0, min(1.0, done / total))
            self.bar.coords(self.fill, 0, 0, int(self.BW * f), self.BH)
            self.lab_pct.config(text="%d %%" % int(f * 100))
        else:
            seg = self.BW // 4
            x = (self.anim * 10) % (self.BW + seg)
            self.bar.coords(self.fill, x - seg, 0, x, self.BH)
            self.lab_pct.config(text="")
        self.btn_cancel.config(state="normal" if cancellable else "disabled")
        added = False
        self.txt.config(state="normal")
        try:
            while True:
                self.txt.insert("end", self.e.log.q.get_nowait() + "\n")
                added = True
        except queue.Empty:
            pass
        self.txt.config(state="disabled")
        if added:
            self.txt.see("end")
        if self.worker is not None and not self.worker.is_alive():
            self.worker = None
            if getattr(self, "closing", False):
                self.close()
                return
            self.result()
            self._center()

    def run(self):
        self.root.mainloop()


def _dpi_aware():
    if sys.platform != "win32":
        return
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def _message_box(title, text):
    if sys.platform == "win32":
        try:
            import ctypes
            return ctypes.windll.user32.MessageBoxW(None, text, title, 0x31)     # OK / Cancel, exclamation
        except Exception:
            pass
    sys.stderr.write("%s\n%s\n" % (title, text))
    return 2


def main(argv=None):
    ap = argparse.ArgumentParser(description="ReBalance of Souls installer")
    ap.add_argument("--dest", default=os.path.join(os.path.dirname(HERE), "BROS-Patch"))
    ap.add_argument("--repo", default=os.environ.get("BROS_REPO_URL") or REPO_URL)
    ap.add_argument("--git")
    ap.add_argument("--python")
    ap.add_argument("--bat", help="InstallerWindows.bat: run in its console when this window cannot open")
    ap.add_argument("--no-shortcut", action="store_true", default=bool(os.environ.get("BROS_NO_SHORTCUT")))
    ap.add_argument("--shortcut-dir", default=os.environ.get("BROS_SHORTCUT_DIR"))
    ap.add_argument("--headless", action="store_true", help="no window: the steps with progress on stdout")
    ap.add_argument("--check-only", action="store_true", help="step 1 and the report only")
    ap.add_argument("--autostart", action="store_true", help="the window starts installing at once")
    a = ap.parse_args(argv)
    log = Log()
    eng = Engine(a.dest, a.repo, a.git, a.python, Report(), log, shortcut=not a.no_shortcut,
                 shortcut_dir=a.shortcut_dir)
    if a.check_only:
        try:
            eng.check()
        except Failed as f:
            eng.result, eng.failure = "failed", ("Check this PC", f.what, f.detail, hint_for(f.what + f.detail))
        print(eng.report_text())
        return 0 if eng.result != "failed" else 1
    if a.headless:
        return _headless(eng)
    try:
        app = App(eng, bat=a.bat, autostart=a.autostart)
    except Exception as ex:
        log("the window could not open: %s\n%s" % (ex, traceback.format_exc()))
        if a.bat and os.path.exists(a.bat):
            if _message_box("ReBalance of Souls - installer", "The installer's window could not open (%s).\n\n"
                            "OK installs in a console window instead." % ex) == 1:
                env = dict(os.environ, BROS_CONSOLE="1")
                subprocess.Popen(["cmd.exe", "/c", a.bat], env=env,
                                 creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
            return 3
        return _headless(eng)
    app.run()
    return {"ok": 0, "failed": 1, "cancelled": 2}.get(eng.result, 4)


def _headless(eng):
    stop = threading.Event()

    def show():
        last = ""
        while not stop.wait(1.0):
            ph, de, done, total, _c, _b, _s = eng.report.snapshot()
            line = "%s: %s%s" % (ph, de, (" (%d %%)" % (100 * done / total)) if total else "")
            if line != last:
                print(line, flush=True)
                last = line
    t = threading.Thread(target=show, daemon=True)
    t.start()
    res = eng.run()
    stop.set()
    t.join(2)
    print(eng.report_text(15))
    return {"ok": 0, "failed": 1, "cancelled": 2}.get(res, 4)


if __name__ == "__main__":
    sys.exit(main())
