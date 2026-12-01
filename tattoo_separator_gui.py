"""Tattoo Separator GUI: build a tattoo mod with switchable tattoos without touching JSON or the command line.

Start it with "Start GUI.bat" (or: python tattoo_separator_gui.py). Everything the README's
"Manual way" does by hand runs here through the WolvenKit CLI and build.py. On the first start it finds
WolvenKit (its own download, or Outfit Refitter's) or offers to download the official release.

Windows .exe (build_exe.bat, PyInstaller): the same file frozen. Settings and the work and output
folders then live next to TattooSeparator.exe, or in %LOCALAPPDATA%/TattooSeparator if that folder is
read-only.

Self-test without a window (needs the Fun Tattoos archive and some tattoo sources):
  python tattoo_separator_gui.py --selftest <empty scratch dir> --fun <Fun Tattoos Angel .archive>
      --arm <arm tattoo mod .archive or .xbm> --png <arm tattoo .png> --body <full-body mod .archive / v_overlay .xbm / .png>
      [--wk <WolvenKit.CLI.exe>]
  (TattooSeparator.exe --selftest ... works too; the windowed exe has no console, so it writes
  selftest.log into the scratch dir and exits 0 / 1.)

GUI test (drives the real window, every button; see guitest.py):
  python tattoo_separator_gui.py --guitest <empty scratch dir> --fun ... --mod ... --xbm ... --png ... [--wk ...]

Threads: workers get only the queue and plain values (task -> _work). Never touch Tk from them.
"""

import collections, contextlib, filecmp, glob, hashlib, io, json, os, platform, queue, re, shutil, subprocess
import sys, tempfile, threading, time, traceback, urllib.request, zipfile

VERSION = "1.4"
HERE = os.path.dirname(
    os.path.abspath(__file__)
)  # bundled files (frozen: PyInstaller's _internal)
sys.path[:0] = [HERE, os.path.join(HERE, "tools")]
import build as tsbuild  # noqa: E402  (build.py next to this file)


LOCAL = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")


def move_old_folder(old, new):
    """Up to 1.1 the tool was called Tattoo Switchers: move its folder over once. -> the folder to use."""
    if not os.path.exists(new) and os.path.isdir(old):
        try:
            os.rename(old, new)
        except OSError:
            return old
    return new


DATA = move_old_folder(
    os.path.join(LOCAL, "TattooSwitcher"), os.path.join(LOCAL, "TattooSeparator")
)
SESSION_FILE = os.path.join(
    DATA, "last_session.txt"
)  # the last session, for the support report


def take_over_old_list(user):
    """1.1 unzipped as TattooSwitcher next to this folder: copy its settings, lists and output over once.
    The old folder stays as it is. -> True if something was copied."""
    old = os.path.join(os.path.dirname(user), "TattooSwitcher")
    if os.path.exists(os.path.join(user, "gui_settings.json")) or not os.path.isfile(
        os.path.join(old, "gui_settings.json")
    ):
        return False
    for n in ("work", "output"):
        if os.path.isdir(os.path.join(old, n)):
            shutil.copytree(
                os.path.join(old, n), os.path.join(user, n), dirs_exist_ok=True
            )
    shutil.copy(os.path.join(old, "gui_settings.json"), user)
    return True


def _user_dir():
    """Where settings, work and output go: this folder, or next to the .exe when frozen."""
    if not getattr(sys, "frozen", False):
        return HERE
    for d in (os.path.dirname(sys.executable), DATA):
        # really try to write: os.access lies on Windows, and tempfile retries forever on a denied folder
        test = os.path.join(d, ".write_test")
        try:
            os.makedirs(d, exist_ok=True)
            open(test, "w").close()
            os.remove(test)
            return d
        except OSError:
            pass
    raise SystemExit("No writable folder for Tattoo Separator's settings.")


USER = _user_dir()
if getattr(sys, "frozen", False):
    with contextlib.suppress(OSError):
        take_over_old_list(USER)

try:
    from PIL import Image
    from split_overlay import split as split_image
except ImportError:  # shown as a message box / console line in main()
    Image = None

SETTINGS = os.path.join(USER, "gui_settings.json")
# row names per language: the bundled lang\ plus translations dropped next to the .exe (TRANSLATING.txt)
LANG_DIRS = (tsbuild.LANG_DIR, os.path.join(USER, "lang"))
OODLE = os.path.join(LOCAL, "oo2ext_7_win64.dll")
# WolvenKit: our own download, or the copy the Outfit Refitter (same author; called Body Refitter in 1.0) got
WK_HOME = os.path.join(DATA, "wolvenkit")
REFITTER_WK = [
    os.path.join(LOCAL, n, "wolvenkit", "WolvenKit.CLI.exe")
    for n in ("OutfitRefitter", "BodyRefitter")
]
WK_VERSION = "9.1.1"
WK_URL = (
    "https://github.com/WolvenKit/WolvenKit/releases/download/%s/WolvenKit.Console-%s.zip"
    % ((WK_VERSION,) * 2)
)
WK_PAGE = "https://github.com/WolvenKit/WolvenKit/releases/tag/" + WK_VERSION
WK_SHA256 = "a14eae46931251635256e7b209cd4aa998ae5039a5fbd506fefaab671bf7f451"  # from the GitHub release page
DOTNET_URL = "https://dotnet.microsoft.com/download/dotnet/10.0"
# as Outfit Refitter writes them: without withMaterials=false, 9.1.1's texture export asks for --gamepath
WK_APPSETTINGS = {
    "Logging": {"LogLevel": {"Default": "Information", "Microsoft": "Warning"}},
    "XbmExportArgs": {"UncookExtension": "dds"},
    "MeshExportArgs": {"withMaterials": False, "isGLBinary": True, "lodFilter": False},
}

# The 8 Fun Tattoos files build.py copies, plus one texture per layer used as the base when a PNG
# is turned into an .xbm (import -k keeps the texture's game settings, takes the PNG's pixels).
TEMPLATES = sorted(
    {
        f
        for k in tsbuild.KINDS.values()
        for f in (k["mesh"], k["app"], k.get("morph"))
        if f
    }
    | {tsbuild.MI_TEMPLATE, tsbuild.CC_TEMPLATE}
)
BASE_XBM = {
    "arm_left": "pwa_tattoo_arm.xbm",
    "arm_right": "pwa_tattoo_arm.xbm",
    "body": "pwa_tattoo_chest.xbm",
}
FUN_REGEX = r"ccxl.(arm|chest)_tattoo.(appearances|materialinstance|inkcc|meshes).|pwa_tattoo_(arm|chest)[.]xbm$"

with open(os.path.join(HERE, "options.example.json"), encoding="utf-8") as _f:
    PARTS = json.load(_f)["parts"]  # same rows/kinds/ui_index as the manual way
PART_NAME = {p["id"]: p["label"].replace(" Tattoo", "") for p in PARTS}
PART_KIND = {p["id"]: p["kind"] for p in PARTS}
SPLIT_PARTS = ("torso", "legs", "chest")
# textures that tattoo mods replace, and the row they belong to ("full" = full-body, split it)
MOD_TEXTURES = {
    "femme_arm_left_01_overlay.xbm": "left_arm",
    "femme_arm_right_01_overlay.xbm": "right_arm",
    "v_overlay.xbm": "full",
}


class UserError(Exception):
    """A problem the user can fix; the message is shown as is."""


RUNNING = set()  # WolvenKit processes still running
STOP = threading.Event()  # the window is closing: a running download stops


def stop_running():
    STOP.set()
    for p in list(RUNNING):
        with contextlib.suppress(OSError):
            p.kill()


def _work(q, fn):
    """Worker thread body. Gets only the queue and fn; fn must not hold Tk objects (widgets, tk
    Variables, the App): if the last reference to one dies in this thread, Tcl aborts the process."""
    try:
        q.put(("done", fn()))
    except UserError as e:
        q.put(("log", "Problem: " + str(e).splitlines()[0]))
        q.put(("error", str(e)))
    except (
        Exception
    ) as e:  # unexpected: full details in the log, short message in the box
        q.put(("log", traceback.format_exc()))
        q.put(
            (
                "error",
                "Something unexpected went wrong:\n%s\n\nDetails are in the log box."
                % e,
            )
        )


def read_picture(path):
    """-> RGBA PIL image, or a plain UserError for anything Pillow can't read."""
    try:
        with Image.open(path) as im:
            return im.convert("RGBA")
    except Exception:
        raise UserError(
            "Can't read this picture:\n%s\n\nIt may be damaged, or not really a PNG. "
            "Open it in an image program and save it again as PNG."
            % os.path.basename(path)
        )


def load_settings():
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_settings(s):
    with open(SETTINGS, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=1)


def slug(text):
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "tattoo"


# ----------------------------------------------------------------------------- WolvenKit CLI
class WolvenKit:
    def __init__(self, exe, log=print):
        if not exe or not os.path.isfile(exe):
            raise UserError(
                "WolvenKit is not set up yet. Click 'WolvenKit...' at the top."
            )
        if os.path.basename(exe).lower() != "wolvenkit.cli.exe":
            raise UserError(
                "That is not the right WolvenKit file (%s)." % os.path.basename(exe)
            )
        self.exe, self.log = exe, log

    def run(self, *args, ok=(0,)):
        args = [str(a) for a in args]
        self.log(
            "  WolvenKit %s %s"
            % (args[0], os.path.basename(args[1]) if len(args) > 1 else "")
        )
        try:
            r = subprocess.Popen(
                [self.exe, *args],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,  # the windowed .exe has no stdin handle to inherit
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as e:
            raise UserError("Could not start WolvenKit (%s)." % e)
        RUNNING.add(r)  # closing the window mid-build stops it (stop_running)
        try:
            out = r.communicate()[0]
        finally:
            RUNNING.discard(r)
        if re.search(
            r"install.{0,30}[.]NET|[.]NET.{0,60}(not found|missing)", out, re.I | re.S
        ):
            raise UserError(
                "WolvenKit needs the free Microsoft .NET 10 Runtime.\nInstall it from %s "
                "(pick '.NET Runtime 10', Windows x64), then try again." % DOTNET_URL
            )
        if (
            r.returncode not in ok
            or "Unhandled exception" in out
            or "Error       ]" in out
        ):
            tail = "\n".join(out.strip().splitlines()[-8:])
            what = {
                "unbundle": "read %s. It may be damaged, or not a Cyberpunk .archive file",
                "archiveinfo": "read %s. It may be damaged, or not a Cyberpunk .archive file",
                "export": "turn %s into a picture. It may be damaged, or not a tattoo texture",
                "--version": "start",
            }.get(args[0], "build the mod files (step '%s')" % args[0])
            if "%s" in what:
                what %= os.path.basename(args[1])
            raise UserError(
                "WolvenKit could not %s.\n\nWolvenKit's last messages (for a bug report):\n%s"
                % (what, tail)
            )
        return out

    def unbundle(self, archive, out, regex):
        os.makedirs(out, exist_ok=True)
        self.run("unbundle", archive, "-o", out, "-r", regex)

    def to_png(self, xbm, out_dir):
        os.makedirs(out_dir, exist_ok=True)
        self.run("export", xbm, "-o", out_dir, "--uext", "png")
        png = os.path.join(out_dir, os.path.splitext(os.path.basename(xbm))[0] + ".png")
        if not os.path.isfile(png):
            raise UserError(
                "WolvenKit did not turn %s into a picture." % os.path.basename(xbm)
            )
        return png

    def listing(self, archive):
        out = self.run("archiveinfo", archive, "-l")
        return [
            l.strip()
            for l in out.splitlines()
            if "\\" in l and not l.lstrip().startswith("[")
        ]


def find_wk(path):
    """A WolvenKit folder, or any file in it -> its WolvenKit.CLI.exe (searched 2 folders deep), or None."""
    top = path if os.path.isdir(path) else os.path.dirname(path)
    for d, dirs, files in os.walk(top):
        if any(f.lower() == "wolvenkit.cli.exe" for f in files):
            return os.path.join(d, "WolvenKit.CLI.exe")
        if d.count(os.sep) - top.count(os.sep) >= 2:
            dirs[:] = []
    return None


def download_wolvenkit(home, url, log, progress):
    """The official WolvenKit release zip -> home/WolvenKit.CLI.exe, checked against its SHA-256.
    Runs in a worker: plain values in, log/progress only put into the queue."""
    parent = os.path.dirname(home)
    os.makedirs(parent, exist_ok=True)
    part = os.path.join(parent, "wolvenkit_download.part")
    tmp = os.path.join(parent, "wolvenkit_unzip")
    log(
        "Downloading WolvenKit %s from its official GitHub page (about 45 MB) ..."
        % WK_VERSION
    )
    h = hashlib.sha256()
    try:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "TattooSeparator"})
            with urllib.request.urlopen(req, timeout=60) as r, open(part, "wb") as f:
                total, got = int(r.headers.get("Content-Length") or 0), 0
                while True:
                    b = r.read(1 << 20)
                    if not b:
                        break
                    if STOP.is_set():
                        raise UserError("The download was stopped.")
                    f.write(b)
                    h.update(b)
                    got += len(b)
                    if total:
                        progress(got / total)
        except OSError as e:
            raise UserError(
                "Could not download WolvenKit. Check your internet connection and try again.\n\n"
                "Or download it yourself: open\n%s\ndownload WolvenKit.Console-%s.zip and unzip it. Then click "
                "'WolvenKit...', choose 'I already have WolvenKit' and pick a file in that folder.\n\n(%s)"
                % (WK_PAGE, WK_VERSION, getattr(e, "reason", None) or e)
            )
        if h.hexdigest() != WK_SHA256:
            raise UserError(
                "The WolvenKit download is damaged (it doesn't match the official file). Please try again."
            )
        log("Download checked (checksum OK). Unpacking ...")
        shutil.rmtree(tmp, ignore_errors=True)
        with zipfile.ZipFile(part) as z:
            z.extractall(tmp)
        found = glob.glob(os.path.join(tmp, "**", "WolvenKit.CLI.exe"), recursive=True)
        if not found:
            raise UserError(
                "The WolvenKit download doesn't contain the expected program. Please try again."
            )
        shutil.rmtree(home, ignore_errors=True)
        shutil.move(os.path.dirname(found[0]), home)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        with contextlib.suppress(OSError):
            os.remove(part)
    return finish_wolvenkit(home, log)


def copy_wolvenkit(exe, home, log):
    """A WolvenKit the user already has -> copied into home (their own copy and its settings stay untouched)."""
    src = os.path.dirname(exe)
    if os.path.normcase(os.path.abspath(src)) != os.path.normcase(
        os.path.abspath(home)
    ):
        log("Copying your WolvenKit from %s ..." % src)
        shutil.rmtree(home, ignore_errors=True)
        shutil.copytree(src, home)
    return finish_wolvenkit(home, log)


def finish_wolvenkit(home, log):
    """Our settings into home's appsettings.json (stock 9.1.1 can't export textures without them), then a test start."""
    exe = os.path.join(home, "WolvenKit.CLI.exe")
    with open(os.path.join(home, "appsettings.json"), "w", encoding="utf-8") as f:
        json.dump(WK_APPSETTINGS, f, indent=1)
    v = (
        WolvenKit(exe, log).run("--version").strip()
    )  # starts? (else: plain .NET message)
    if not v.startswith(WK_VERSION):
        log(
            "Note: this WolvenKit is version %s; this program is tested with %s."
            % (v[:20], WK_VERSION)
        )
    log("WolvenKit is ready.")
    return exe


def is_game_dir(p):
    return bool(p) and os.path.isfile(
        os.path.join(p, "bin", "x64", "Cyberpunk2077.exe")
    )


def _reg(root, key, value):
    try:
        import winreg

        with winreg.OpenKey(root, key) as k:
            return winreg.QueryValueEx(k, value)[0]
    except OSError:
        return None


def find_game():
    """Steam libraries, GOG and Epic installs, then common folders. -> path or None. (From Outfit Refitter.)"""
    try:
        import winreg
    except ImportError:
        return None
    cands = []
    steam = _reg(
        winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"
    ) or _reg(
        winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"
    )
    if steam:
        libs = [steam]
        try:
            with open(
                os.path.join(steam, "steamapps", "libraryfolders.vdf"), encoding="utf-8"
            ) as f:
                libs += [
                    p.replace("\\\\", "\\")
                    for p in re.findall(r'"path"\s+"([^"]+)"', f.read())
                ]
        except OSError:
            pass
        cands += [
            os.path.join(l, "steamapps", "common", "Cyberpunk 2077") for l in libs
        ]
    for key in (
        r"SOFTWARE\WOW6432Node\GOG.com\Games\1423049311",
        r"SOFTWARE\GOG.com\Games\1423049311",
    ):
        cands.append(_reg(winreg.HKEY_LOCAL_MACHINE, key, "path"))
    for m in glob.glob(r"C:\ProgramData\Epic\EpicGamesLauncher\Data\Manifests\*.item"):
        try:
            with open(m, encoding="utf-8") as f:
                j = json.load(f)
            if "cyberpunk" in j.get("DisplayName", "").lower():
                cands.append(j.get("InstallLocation"))
        except (OSError, ValueError):
            pass
    for drive in "CDEFGH":
        for sub in (
            r"Program Files (x86)\Steam\steamapps\common",
            r"SteamLibrary\steamapps\common",
            r"GOG Galaxy\Games",
            r"Program Files\Epic Games",
            r"Games",
        ):
            cands.append(os.path.join(drive + ":\\", sub, "Cyberpunk 2077"))
    return next((c for c in cands if is_game_dir(c)), None)


def oodle_ok():
    return os.path.isfile(OODLE)


def install_oodle(game):
    """WolvenKit only compresses textures correctly with the game's Oodle DLL in %LOCALAPPDATA%."""
    src = os.path.join(game, "bin", "x64", "oo2ext_7_win64.dll")
    if not os.path.isfile(src):
        raise UserError(
            "That doesn't look like the Cyberpunk 2077 folder (bin\\x64\\oo2ext_7_win64.dll is missing)."
        )
    shutil.copy(src, OODLE)


# ----------------------------------------------------------------------------- templates
def templates_missing(tdir):
    return [n for n in TEMPLATES if not os.path.isfile(os.path.join(tdir, n + ".json"))]


def import_templates(wk, src, tdir, log=print):
    """src = Fun Tattoos Angel .archive, or a folder with the 8 serialized JSONs (+ optional base .xbm)."""
    os.makedirs(tdir, exist_ok=True)
    if os.path.isdir(src):
        found = {}
        for d, _, files in os.walk(src):
            for f in files:
                found.setdefault(f.lower(), os.path.join(d, f))
        missing = [n for n in TEMPLATES if n.lower() + ".json" not in found]
        if missing:
            raise UserError(
                "This folder is missing these template files:\n  "
                + "\n  ".join(n + ".json" for n in missing)
            )
        for f in [n + ".json" for n in TEMPLATES] + list(set(BASE_XBM.values())):
            if f.lower() in found:  # base .xbm is optional (only PNG tattoos need it)
                shutil.copy(found[f.lower()], os.path.join(tdir, f))
        log("Templates copied from the folder.")
        return
    if not src.lower().endswith(".archive"):
        raise UserError(
            "Please pick the Fun Tattoos .archive file (or a folder of JSON files)."
        )
    with tempfile.TemporaryDirectory(prefix="tattoo_tpl_") as tmp:
        log("Taking the needed parts out of %s ..." % os.path.basename(src))
        wk.unbundle(src, os.path.join(tmp, "raw"), FUN_REGEX)
        files = {}
        for d, _, fs in os.walk(os.path.join(tmp, "raw")):
            for f in fs:
                files[f] = os.path.join(d, f)
        missing = [
            n for n in TEMPLATES + sorted(set(BASE_XBM.values())) if n not in files
        ]
        if missing:
            raise UserError(
                "This doesn't look like the Fun Tattoos archive for the Angel body.\n"
                "Pick fun_tattoos_angel_funsix.archive (from the Fun Tattoos download).\nMissing inside:\n  "
                + "\n  ".join(missing)
            )
        flat = os.path.join(tmp, "flat")
        os.makedirs(flat)
        for n in TEMPLATES:
            shutil.copy(files[n], flat)
        wk.run("convert", "serialize", flat, "-o", tdir)
        for n in set(BASE_XBM.values()):
            shutil.copy(files[n], tdir)
    if templates_missing(tdir):
        raise UserError(
            "WolvenKit did not convert all templates: "
            + ", ".join(templates_missing(tdir))
        )
    log("Fun Tattoos file ready (%d parts taken out)." % len(TEMPLATES))


# ----------------------------------------------------------------------------- tattoo sources
def scan_mod(wk, archive):
    """-> [(depot path, row or 'full')] for the tattoo textures inside a tattoo mod's .archive."""
    return [
        (p, MOD_TEXTURES[p.rsplit("\\", 1)[-1].lower()])
        for p in wk.listing(archive)
        if p.rsplit("\\", 1)[-1].lower() in MOD_TEXTURES
    ]


def extract_mod_texture(wk, archive, depot, out):
    name = depot.rsplit("\\", 1)[-1]
    wk.unbundle(
        archive,
        out,
        r"(^|[^a-z0-9_])" + re.escape(name.lower()).replace(r"\.", "[.]") + "$",
    )
    p = os.path.join(out, *depot.split("\\"))
    if not os.path.isfile(p):
        raise UserError(
            "Could not extract %s from %s." % (name, os.path.basename(archive))
        )
    return p


# ----------------------------------------------------------------------------- one mod = one list
class Project:
    """work/<prefix>/: list.json (the tattoo list), textures/, options.json + options.lock.json (build.py)."""

    def __init__(self, base, prefix):
        if not re.fullmatch(r"[a-z][a-z0-9_]{1,23}", prefix or ""):
            raise UserError(
                "Mod name: 2-24 characters, lowercase letters, digits and _ , starting with a letter (e.g. mytat)."
            )
        self.base, self.prefix = base, prefix
        self.dir = os.path.join(base, "work", prefix)
        self.tex = os.path.join(self.dir, "textures")
        self.tattoos, self.alpha = [], 1.0
        self.sources = []  # file names of the tattoo mods (.archive) designs were taken from
        try:
            with open(os.path.join(self.dir, "list.json"), encoding="utf-8") as f:
                d = json.load(f)
            self.tattoos, self.alpha = d["tattoos"], d.get("diffuse_alpha", 1.0)
            self.sources = list(d.get("sources", []))
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            raise UserError(
                "The tattoo list of '%s' is damaged and can't be read:\n%s\n\n"
                "Pick another mod name, or delete that file to start this mod's list again."
                % (prefix, os.path.join(self.dir, "list.json"))
            )

    def save(self):
        os.makedirs(self.tex, exist_ok=True)
        with open(os.path.join(self.dir, "list.json"), "w", encoding="utf-8") as f:
            json.dump(
                {
                    "diffuse_alpha": self.alpha,
                    "tattoos": self.tattoos,
                    "sources": self.sources,
                },
                f,
                indent=1,
            )

    def locked(self):
        """Keys already in a built mod (build.py's options.lock.json): they keep their place forever."""
        try:
            with open(
                os.path.join(self.dir, "options.lock.json"), encoding="utf-8"
            ) as f:
                ids = [i for v in json.load(f).values() for i in v]
        except FileNotFoundError:
            return set()
        return {i[len(self.prefix) + 1 :] for i in ids}

    def file(self, t, preview=False):
        return (
            os.path.join(self.tex, t["preview" if preview else "file"])
            if t.get("preview" if preview else "file")
            else None
        )

    def add(self, label, part, src=None, image=None, preview=None, origin=None):
        """src = .png/.xbm file to copy, or image = PIL image to save as PNG. Returns the new row.
        origin = file name the design came from (shown in the support report)."""
        label = label.strip()
        if not label:
            raise UserError("Please give the tattoo a name.")
        if part not in PART_NAME:
            raise UserError("Please pick a body part.")
        keys = {t["key"] for t in self.tattoos} | self.locked()
        key = base = "%s_%s" % (slug(label), part)
        n = 2
        while key in keys:
            key, n = "%s_%d" % (base, n), n + 1
        os.makedirs(self.tex, exist_ok=True)
        ext = ".png" if image is not None else os.path.splitext(src)[1].lower()
        if ext not in (".png", ".xbm"):
            raise UserError("Tattoo pictures must be .png or .xbm files.")
        if ext == ".png" and image is None:
            image = read_picture(
                src
            )  # checks it, and RGBA PNGs are what WolvenKit imports
        t = {"key": key, "label": label, "part": part, "file": key + ext}
        if origin:
            t["source"] = origin
        if image is not None:
            image.save(self.file(t))
        else:
            shutil.copy(src, self.file(t))
        if preview:
            t["preview"] = key + ".preview.png"
            shutil.copy(preview, self.file(t, True))
        self.tattoos.append(t)
        self.save()
        return t

    def remove(self, key):
        if key in self.locked():
            raise UserError(
                "This tattoo is already part of a built mod, so it can't be removed.\n\n"
                "Saves remember tattoos by their position in the list. Removing one would shift every "
                "tattoo after it, and old saves would suddenly show a different tattoo.\n\n"
                "You can rename it instead."
            )
        t = next(t for t in self.tattoos if t["key"] == key)
        self.tattoos.remove(t)
        for p in (self.file(t), self.file(t, True)):
            if p and os.path.isfile(p):
                os.remove(p)
        self.save()

    def rename(self, key, label):
        if not label.strip():
            raise UserError("The name can't be empty.")
        next(t for t in self.tattoos if t["key"] == key)["label"] = label.strip()
        self.save()

    def options(self):
        root = self.prefix + "/tattoos"
        return {
            "prefix": self.prefix,
            "depot_root": root,
            "diffuse_alpha": round(float(self.alpha), 2),
            "parts": PARTS,
            "options": [
                {
                    "id": "%s_%s" % (self.prefix, t["key"]),
                    "part": t["part"],
                    "label": t["label"],
                    "texture": "%s/textures/%s.xbm" % (root, t["key"]),
                }
                for t in self.tattoos
            ],
        }

    def build(self, wk, tdir, out_dir, log=print):
        """Whole pipeline -> (<prefix>_tattoos.archive, <prefix>_tattoos.archive.xl) in out_dir."""
        if not self.tattoos:
            raise UserError("Add at least one tattoo first.")
        if templates_missing(tdir):
            raise UserError(
                "The Fun Tattoos file is not set up yet. Click 'Fun Tattoos file...' first."
            )
        for t in self.tattoos:
            if not os.path.isfile(self.file(t)):
                raise UserError(
                    "The picture for '%s' is missing:\n%s" % (t["label"], self.file(t))
                )
            if t["file"].endswith(".png") and not os.path.isfile(
                os.path.join(tdir, BASE_XBM[PART_KIND[t["part"]]])
            ):
                raise UserError(
                    "PNG tattoos need a base texture from the Fun Tattoos archive.\n"
                    "Click 'Fun Tattoos file...' and pick the Fun Tattoos .archive (not a JSON folder)."
                )
        cfg = os.path.join(self.dir, "options.json")
        with open(cfg, "w", encoding="utf-8") as f:
            json.dump(self.options(), f, indent=1)
        work = os.path.join(self.dir, "build")
        jdir = os.path.join(work, "json")
        log("Writing the mod files (build.py) ...")
        buf = (
            io.StringIO()
        )  # build.py prints a long file list; only its summary line goes to the log
        try:
            tsbuild.check_order(
                cfg, {p["id"]: p for p in PARTS}, self.options()["options"]
            )  # before wiping work
            shutil.rmtree(work, ignore_errors=True)
            with contextlib.redirect_stdout(buf):
                xl, textures = tsbuild.build(tdir, jdir, cfg, LANG_DIRS)
            log("  " + buf.getvalue().splitlines()[0])
        except tsbuild.OrderError:
            raise UserError(
                "The tattoo list no longer matches the mod you built before.\n\n"
                "Tattoos that are already in a built mod must stay in the same order (saves remember the "
                "position). Undo the change, or start a new mod with a different mod name."
            )
        except AssertionError as e:
            raise UserError("The build stopped: %s" % e)

        name = self.prefix + "_tattoos"
        proj = os.path.join(work, name)  # pack names the archive after this folder
        # build.py writes every file flat into depot_root; deserialize flattens folders anyway
        rdir = os.path.join(proj, self.prefix, "tattoos")
        os.makedirs(rdir)
        log("Converting to game files ...")
        wk.run(
            "convert",
            "deserialize",
            os.path.join(jdir, self.prefix, "tattoos"),
            "-o",
            rdir,
        )
        raw = os.path.join(work, "raw")
        pngs = 0
        for t in self.tattoos:
            rel = os.path.join(self.prefix, "tattoos", "textures", t["key"])
            os.makedirs(os.path.dirname(os.path.join(proj, rel)), exist_ok=True)
            if t["file"].endswith(".xbm"):
                shutil.copy(self.file(t), os.path.join(proj, rel + ".xbm"))
            else:  # copy a base .xbm, then import the PNG over it keeping its settings
                shutil.copy(
                    os.path.join(tdir, BASE_XBM[PART_KIND[t["part"]]]),
                    os.path.join(proj, rel + ".xbm"),
                )
                os.makedirs(os.path.dirname(os.path.join(raw, rel)), exist_ok=True)
                shutil.copy(self.file(t), os.path.join(raw, rel + ".png"))
                pngs += 1
        if pngs:
            log("Turning %d PNG picture(s) into game textures ..." % pngs)
            out = wk.run(
                "import", raw, "-k", "-o", proj, ok=(0, 3)
            )  # exits 3 after a successful -k import
            if "Imported %d/%d" % (pngs, pngs) not in out:
                raise UserError(
                    "WolvenKit could not import all PNG pictures:\n"
                    + "\n".join(out.strip().splitlines()[-6:])
                )
        log("Packing ...")
        os.makedirs(out_dir, exist_ok=True)
        archive = os.path.join(out_dir, name + ".archive")
        if os.path.exists(archive):
            os.remove(archive)
        wk.run("pack", proj, "-o", out_dir)
        if not os.path.isfile(archive):
            raise UserError("WolvenKit did not create %s." % archive)
        xl_out = os.path.join(out_dir, os.path.basename(xl))
        shutil.copy(xl, xl_out)

        # check: everything build.py wrote + every texture is inside the archive
        want = {
            p[: -len(".json")].lower() for p in _rel_files(jdir) if p.endswith(".json")
        } | {t.lower() for t in textures}
        have = {p.lower() for p in wk.listing(archive)}
        if want - have:
            raise UserError(
                "The packed archive is missing:\n  " + "\n  ".join(sorted(want - have))
            )
        log("Checked: all %d files are in the archive." % len(want))
        return archive, xl_out


def _rel_files(d):
    return [
        os.path.relpath(os.path.join(r, f), d) for r, _, fs in os.walk(d) for f in fs
    ]


REMOVE_OLD = (
    "Important: after installing your built tattoo mod, remove the original tattoo mods you took the designs "
    "from (e.g. a full-body tattoo mod). Otherwise they keep painting the tattoo onto the skin, even when the "
    "row is set to Off."
)


def still_installed(game, names):
    """Tattoo mods the designs came from that are still in archive/pc/mod (any subfolder, any case)."""
    want = {n.lower() for n in names}
    mod = os.path.join(game, "archive", "pc", "mod")
    return sorted(
        os.path.relpath(os.path.join(d, f), mod)
        for d, _, fs in os.walk(mod)
        for f in fs
        if f.lower() in want
    )


def install(files, game):
    if not os.path.isdir(os.path.join(game, "archive", "pc")):
        raise UserError(
            "That doesn't look like the Cyberpunk 2077 folder (there is no archive\\pc inside)."
        )
    mod = os.path.join(game, "archive", "pc", "mod")
    os.makedirs(mod, exist_ok=True)
    for f in files:
        shutil.copy(f, mod)
    return mod


def prepare_source(wk, path, tmp):
    """A picked file -> [(source file, preview png or None, suggested row or 'full' or None, name)]."""
    stem = os.path.splitext(os.path.basename(path))[0]
    ext = os.path.splitext(path)[1].lower()
    if ext == ".png":
        return [(path, path, None, stem)]
    if ext == ".xbm":
        return [
            (
                path,
                wk.to_png(path, tmp),
                MOD_TEXTURES.get(os.path.basename(path).lower()),
                stem,
            )
        ]
    if ext == ".archive":
        found = scan_mod(wk, path)
        if not found:
            raise UserError(
                "No tattoo pictures found in this archive.\nI look for femme_arm_left_01_overlay.xbm, "
                "femme_arm_right_01_overlay.xbm and v_overlay.xbm (what arm and full-body tattoo mods replace)."
            )
        res = []
        for i, (depot, row) in enumerate(found):
            x = extract_mod_texture(wk, path, depot, os.path.join(tmp, str(i)))
            res.append((x, wk.to_png(x, os.path.join(tmp, str(i), "png")), row, stem))
        return res
    raise UserError("Please pick a .png, an .xbm or a tattoo mod's .archive.")


# ----------------------------------------------------------------------------- support report
class Session:
    """What happened in this window (clicks, choices, log lines, errors, messages), for the support
    report. Locked, so any thread may add; only kept in memory and in SESSION_FILE."""

    MAX = 5000  # ponytail: oldest lines dropped beyond this; plenty for one session

    def __init__(self):
        self.lock = threading.Lock()
        self.lines = collections.deque(maxlen=self.MAX)
        self.dropped = 0
        self.started = time.strftime("%Y-%m-%d %H:%M:%S")

    def add(self, kind, text):
        line = "%s  %-7s %s" % (time.strftime("%H:%M:%S"), kind, str(text)[:20000])
        with self.lock:
            self.dropped += len(self.lines) == self.MAX
            self.lines.append(line)

    def text(self):
        with self.lock:
            head = "Session started %s (Tattoo Separator %s)" % (self.started, VERSION)
            if self.dropped:
                head += ", %d older lines dropped" % self.dropped
            return "\n".join([head, *self.lines])

    def save(self):
        with contextlib.suppress(OSError):
            os.makedirs(os.path.dirname(SESSION_FILE), exist_ok=True)
            with open(SESSION_FILE, "w", encoding="utf-8") as f:
                f.write(self.text())


def read_previous_session():
    try:
        with open(SESSION_FILE, encoding="utf-8", errors="replace") as f:
            return f.read()[-500000:]
    except OSError:
        return ""


def redact(text, profile, user):
    """The Windows user name (and the profile folder's name) -> <user>, everywhere."""
    for n in {user, os.path.basename(profile.rstrip("\\/"))} - {"", None}:
        e = re.escape(n)
        text = re.sub(
            r"(?i)(?<=[\\/])%s(?=[\\/]|$|[^A-Za-z0-9])" % e, "<user>", text
        )  # in paths
        if len(n) >= 3:  # also as a word (short names would hit normal words)
            text = re.sub(r"(?i)(?<![A-Za-z0-9])%s(?![A-Za-z0-9])" % e, "<user>", text)
        text = re.sub(
            r"(?i)(?<=[\\/])%s~\d" % re.escape(n[:6]), "<user>~", text
        )  # 8.3 short path
    return text


def file_version(path):
    """Windows file version of an .exe / .dll ('1.2.3.4'), or None."""
    try:
        import ctypes

        v = ctypes.windll.version
        n = v.GetFileVersionInfoSizeW(path, None)
        if not n:
            return None
        buf = ctypes.create_string_buffer(n)
        if not v.GetFileVersionInfoW(path, 0, n, buf):
            return None
        p, ln = ctypes.c_void_p(), ctypes.c_uint()
        if (
            not v.VerQueryValueW(buf, "\\", ctypes.byref(p), ctypes.byref(ln))
            or ln.value < 16
        ):
            return None
        ms, ls = ctypes.cast(p, ctypes.POINTER(ctypes.c_uint32 * 4)).contents[
            2:4
        ]  # VS_FIXEDFILEINFO
        return "%d.%d.%d.%d" % (ms >> 16, ms & 0xFFFF, ls >> 16, ls & 0xFFFF)
    except Exception:
        return None


def _size(p):
    st = os.stat(p)
    return "{:,} bytes, changed {}".format(
        st.st_size, time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))
    )


REPORT_CAP = 3_000_000  # characters


def support_report(info):
    """Plain values from the window (App.report_info) -> the report text. Never raises: a part that
    can't be checked says so in the report. Reads file names and sizes only, never file contents."""
    out = []
    w = out.append
    s, prefix = info["settings"], info["prefix"]

    def section(title, fn):
        w("\n" + title + "\n" + "=" * len(title))
        try:
            fn()
        except Exception as e:
            w("(could not check this part: %s: %s)" % (type(e).__name__, e))

    def about():
        w("Tattoo Separator %s" % VERSION)
        w("Windows: %s" % platform.platform())
        w(
            "Running as: "
            + (
                "TattooSeparator.exe"
                if info["frozen"]
                else "Python source (Python %s)" % sys.version.split()[0]
            )
        )
        w("Report made: %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
        w("Data folder (settings, work, output): %s" % info["user"])
        w("App data folder: %s" % info["data"])

    def setup():
        wk = info["wk"]
        w("WolvenKit: %s" % (wk or "not set"))
        if wk:
            w("  version: %s" % (file_version(wk) or "unknown"))
        miss = templates_missing(info["tdir"])
        w(
            "Fun Tattoos file: "
            + (
                "set, all %d template parts extracted" % len(TEMPLATES)
                if not miss
                else "not set"
                if len(miss) == len(TEMPLATES)
                else "incomplete, missing: " + ", ".join(miss)
            )
        )
        base = sorted(
            n
            for n in set(BASE_XBM.values())
            if not os.path.isfile(os.path.join(info["tdir"], n))
        )
        w(
            "  base textures for PNG tattoos: "
            + ("present" if not base else "missing: " + ", ".join(base))
        )
        w("Game folder (remembered): %s" % (s.get("game") or "not set"))
        w(
            "oo2ext_7_win64.dll (needed by WolvenKit): %s"
            % ("present" if os.path.isfile(info["oodle"]) else "missing")
        )

    def mod():
        if not prefix:
            return w("No mod loaded.")
        w("Mod name: %s" % prefix)
        w("Ink strength: %.2f" % info["alpha"])
        locked = set(info["locked"])
        w("Tattoos (%d):" % len(info["tattoos"]))
        for i, t in enumerate(info["tattoos"], 1):
            w(
                "  %d. %s | %s | source: %s | picture: %s | %s"
                % (
                    i,
                    t.get("label"),
                    PART_NAME.get(t.get("part"), t.get("part")),
                    t.get("source") or "(not recorded)",
                    t.get("file"),
                    "in built mod" if t.get("key") in locked else "new",
                )
            )
        lock = os.path.join(info["project_dir"], "options.lock.json")
        try:
            with open(lock, encoding="utf-8") as f:
                n = sum(len(v) for v in json.load(f).values())
            w("Lock file (options.lock.json): present, %d tattoos locked" % n)
        except FileNotFoundError:
            w("Lock file (options.lock.json): not there (never built)")
        except (OSError, ValueError, TypeError, AttributeError) as e:
            w("Lock file (options.lock.json): DAMAGED (%s)" % e)
        w("Last build in this session: %s" % (info["last_build"] or "none"))
        w("Output folder: %s" % info["out"])
        for n in info["outputs"]:
            p = os.path.join(info["out"], n)
            w("  %s: %s" % (n, _size(p) if os.path.isfile(p) else "missing"))
        w(
            "Original tattoo mods the designs came from: %s"
            % (", ".join(info["sources"]) or "none recorded")
        )

    def session():
        w("--- This session ---")
        w(info["session"])
        w("\n--- Previous session ---")
        w(info["previous"].strip() or "(none recorded)")

    def game():
        g = (
            s.get("game")
            if s.get("game") and os.path.isdir(s.get("game"))
            else find_game()
        )
        w("Game folder: %s" % (g or "NOT FOUND"))
        if not g:
            return
        w(
            "Cyberpunk2077.exe: %s"
            % ("present" if is_game_dir(g) else "MISSING (wrong folder?)")
        )
        for name, rel in (
            ("ArchiveXL", r"red4ext\plugins\ArchiveXL\ArchiveXL.dll"),
            ("RED4ext", r"red4ext\RED4ext.dll"),
        ):
            p = os.path.join(g, rel)
            v = os.path.isfile(p) and file_version(p)
            w(
                "%s (%s): %s"
                % (
                    name,
                    rel,
                    ("present, version %s" % v if v else "present")
                    if os.path.isfile(p)
                    else "MISSING",
                )
            )
        modd = os.path.join(g, "archive", "pc", "mod")
        files = sorted(
            os.path.relpath(os.path.join(d, f), modd)
            for d, _, fs in os.walk(modd)
            for f in fs
        )
        w(r"archive\pc\mod: %d files" % len(files))
        base = lambda r: os.path.basename(r).lower()  # noqa: E731
        angel = [
            r for r in files if re.search(r"angel.?body.?mod|hyst.?angel", base(r))
        ]
        w(
            "Angel body archive: "
            + (
                "found: " + ", ".join(angel)
                if angel
                else "not found by file name (looked for names like 05_Hyst_Angel_BodyMod.archive)"
            )
        )
        ours = {n.lower() for n in info["outputs"]}
        for n in info["outputs"]:
            hits = [r for r in files if base(r) == n.lower()]
            if not hits:
                w("Your built %s: NOT INSTALLED" % n)
            src = os.path.join(info["out"], n)
            for r in hits:
                same = os.path.isfile(src) and filecmp.cmp(
                    src, os.path.join(modd, r), shallow=False
                )
                w(
                    r"Your built %s: installed (archive\pc\mod\%s), %s"
                    % (
                        n,
                        r,
                        "same as the output folder file"
                        if same
                        else "DIFFERENT from the output folder file (install again?)",
                    )
                )
        srcs = {n.lower() for n in info["sources"]}
        left = [r for r in files if base(r) in srcs]
        w(
            "Original tattoo mods still installed: "
            + (
                ", ".join(left)
                if left
                else "none"
                if srcs
                else "none recorded to check"
            )
        )
        fun = [
            r for r in files if base(r).startswith("fun_tattoos") or "funsix" in base(r)
        ]
        w(
            "Fun Tattoos in the game: "
            + (
                "yes: %s (not needed for your built mod; it may add its own tattoo rows)"
                % ", ".join(fun)
                if fun
                else "no"
            )
        )
        other = [
            r
            for r in files
            if re.search(r"tat+o+|overlay", base(r))
            and base(r) not in ours | srcs
            and r not in fun
        ]
        w(
            "Other mods that may change tattoos or skin overlays (by file name only, not looked inside): "
            + (
                ", ".join(other[:50])
                + (" ... and %d more" % (len(other) - 50) if len(other) > 50 else "")
                if other
                else "none"
            )
        )

    w("Tattoo Separator support report")
    w(
        "Plain text. Your Windows user name is replaced by <user>. No file contents are included."
    )
    section("1. Program", about)
    section("2. Setup", setup)
    section("3. Current mod", mod)
    section("4. What happened (log)", session)
    section("5. Game folder check", game)
    text = redact("\n".join(out), info["profile"], info["username"])
    if len(text) > REPORT_CAP:
        text = text[:REPORT_CAP] + "\n\n(report cut: too long)"
    return text


def write_support_report(info):
    """-> path of the written report: the output folder, else the app data folder, else TEMP."""
    text = support_report(info)
    name = time.strftime("TattooSeparator_support_%Y-%m-%d_%H%M%S.txt")
    err = None
    for d in (info["out"], info["data"], tempfile.gettempdir()):
        try:
            os.makedirs(d, exist_ok=True)
            p = os.path.join(d, name)
            with open(p, "w", encoding="utf-8") as f:
                f.write(text)
            return p
        except OSError as e:
            err = e
    raise UserError("Could not save the support report (%s)." % err)


def show_in_explorer(path):
    """Open the file's folder with the file selected."""
    try:
        subprocess.Popen('explorer /select,"%s"' % path)
    except OSError:
        os.startfile(os.path.dirname(path))


# ----------------------------------------------------------------------------- self-test
def selftest(a):
    base = os.path.abspath(a.selftest)
    exe = a.wk or load_settings().get("wolvenkit")
    wk = WolvenKit(exe)
    assert oodle_ok(), "oo2ext_7_win64.dll missing in %LOCALAPPDATA%"
    tdir = os.path.join(base, "work", "templates")
    import_templates(wk, a.fun, tdir)
    shutil.rmtree(os.path.join(base, "work", "tguitest"), ignore_errors=True)
    p = Project(base, "tguitest")
    tmp = os.path.join(base, "incoming")

    arm = prepare_source(wk, a.arm, os.path.join(tmp, "arm"))
    src, prev, row, name = next(x for x in arm if x[2] in ("left_arm", "right_arm"))
    p.add("Mod Arm", row, src=src, preview=prev)  # xbm copied as is
    p.add("My PNG", "left_arm", src=a.png)  # PNG -> import -k
    body = prepare_source(wk, a.body, os.path.join(tmp, "body"))
    full = next(x for x in body if x[2] in ("full", None))
    parts = split_image(Image.open(full[1]), 0.59)
    for part in SPLIT_PARTS:
        p.add("Body", part, image=parts[part])
    assert [t["part"] for t in p.tattoos] == [
        row,
        "left_arm",
        "torso",
        "legs",
        "chest",
    ], p.tattoos
    p.alpha = 0.8

    out = os.path.join(base, "output")
    archive, xl = p.build(wk, tdir, out)
    listing = wk.listing(archive)
    print("archive contents:", *listing, sep="\n  ")
    xbms = [l for l in listing if l.endswith(".xbm")]
    assert len(xbms) == 5, xbms
    with open(xl, encoding="utf-8") as f:
        xltext = f.read()
    print("archive.xl:\n" + xltext)
    assert (
        xltext
        == "customizations:\n  female: tguitest\\tattoos\\tguitest_tattoos_pwa.inkcharcustomization\n"
    )
    # PNG became a real texture with the PNG's size
    j = os.path.join(base, "chk")
    os.makedirs(j, exist_ok=True)
    png_xbm = os.path.join(
        p.dir,
        "build",
        "tguitest_tattoos",
        "tguitest",
        "tattoos",
        "textures",
        p.tattoos[1]["key"] + ".xbm",
    )
    wk.run("convert", "serialize", png_xbm, "-o", j)
    with open(
        os.path.join(j, os.path.basename(png_xbm) + ".json"), encoding="utf-8"
    ) as f:
        rc = json.load(f)["Data"]["RootChunk"]
    assert (rc["width"], rc["height"]) == Image.open(a.png).size, (
        rc["width"],
        rc["height"],
    )
    with open(os.path.join(p.dir, "options.json"), encoding="utf-8") as f:
        assert json.load(f)["diffuse_alpha"] == 0.8

    # append-only: built rows can't be removed, a reorder is refused with a plain message
    try:
        p.remove(p.tattoos[0]["key"])
        raise AssertionError("removing a built tattoo was allowed")
    except UserError:
        pass
    p.add("New One", "left_arm", src=a.png)
    p.rename(p.tattoos[-1]["key"], "Renamed")
    p.remove(p.tattoos[-1]["key"])  # never built -> allowed
    p.add("New One", "left_arm", src=a.png)
    p.tattoos[1], p.tattoos[-1] = (
        p.tattoos[-1],
        p.tattoos[1],
    )  # new left arm before the built one
    try:
        p.build(wk, tdir, out)
        raise AssertionError("reorder was not refused")
    except UserError as e:
        assert "same order" in str(e), e
    print("SELFTEST OK:", archive)


# ----------------------------------------------------------------------------- window
HELP_TEXT = """What this program does
It builds one small mod that adds tattoo choices to the character editor (the mirror). Each body part (left arm, right arm, torso, legs, chest) gets its own setting, so you can switch tattoos on and off in the game instead of having a tattoo mod that is always on.
For now it works only for a female V with the Angel body.

You need: ArchiveXL (installed in the game) and the Fun Tattoos download. WolvenKit (a free modding tool) is set up by the program itself.

The line at the top of the window always tells you the next step.

IMPORTANT: remove the original tattoo mods
After installing your built tattoo mod, remove the original tattoo mods you took the designs from (e.g. a full-body tattoo mod). Otherwise they keep painting the tattoo onto the skin, even when the row is set to Off. After 'Install to game...' the program lists the ones it still finds in your game.

Steps, in order
1. WolvenKit (once). On the first start the program asks: "Download it now automatically?". Click 'Yes, download it'. It downloads WolvenKit 9.1.1 (about 45 MB) from WolvenKit's official GitHub page and checks the file. If you use the Outfit Refitter, its WolvenKit is used and nothing is asked.
   If you already have WolvenKit, click 'I already have WolvenKit' and pick the WolvenKit program, or any file in your WolvenKit folder. The program finds the part it needs and copies it into its own folder; your WolvenKit stays as it is. 'WolvenKit...' (top right) changes it later.
   WolvenKit needs the free Microsoft .NET 10 Runtime. If it is missing, the program tells you where to get it.

2. Fun Tattoos file (once). Download Fun Tattoos from Nexus Mods:
   https://www.nexusmods.com/cyberpunk2077/mods/33230
   You need the file called "Fun Tattoos Angel Body". Click 'Fun Tattoos file...' and pick fun_tattoos_angel_funsix.archive from that download. The program takes out only the parts it needs. 'Fun Tattoos file' then says 'ready'.

3. Name your mod and set the ink. Type a short name in 'Mod name' (lowercase letters, digits and _, for example mytat). 'Ink strength': 1.0 is full colour, 0.6 looks faded.

4. Add tattoos. Every tattoo becomes one choice in the character editor.
   - 'Add picture (PNG)...': your own picture. Type the name shown in the game and pick the body part.
   - 'Add from tattoo mod...': pick a tattoo mod's .archive (or an .xbm from it). The program finds the left arm, right arm and full-body pictures inside.
   - 'Split full-body picture...': for a picture that covers the whole body. It is cut into three choices: Torso (the upper body, left of the red line), Legs (right of the red line) and Chest (the whole picture, uncut). Leave the red line at 0.59 unless a design is cut in the wrong place. Untick the parts you don't want.
   - 'Rename...' changes the name shown in the game. 'Remove' takes a new tattoo off the list.

5. Build. Click 'Build mod' and wait a minute or two. The first time, it copies one file WolvenKit needs from your game (oo2ext_7_win64.dll). It finds the game by itself; only if it can't, it asks for your Cyberpunk 2077 folder. Nothing in the game is changed. You get two files in the output folder ('Open folder' shows it).

6. Install. Click 'Install to game...' and pick your Cyberpunk 2077 folder (the one that contains 'bin' and 'archive'). Or copy both files into Cyberpunk 2077\\archive\\pc\\mod yourself.

7. Remove the old tattoo mods you took the designs from. Otherwise they keep painting their tattoo onto the skin, even when the setting is Off.

The one rule: add, never remove or move
The game saves your choice as a position in the list ("the 3rd tattoo"). So tattoos that are already in a built mod (marked 'in built mod') can't be removed or moved, or old saves would suddenly show a different tattoo. You can still rename them. You can always add new tattoos: they go to the end of the list. Then build and install again.

Good to know
- Your list is kept and comes back when you start the program again.
- A different mod name starts a separate mod with its own list.
- The box at the bottom of the window shows what the program did. If something goes wrong, a message tells you what to do.

Having a problem?
Click 'Support report...' (bottom right). It saves one text file in the output folder and shows it. Send that file to the mod author. It lists what you clicked, what the program did, the error messages, your setup and which needed mods it finds in your game. Your Windows user name is replaced by <user>, and no files are included. You can open it first to see what's inside.
"""


def run_gui(setup=None):
    """Open the window. setup(root, app), if given, runs before the main loop (used by --guitest)."""
    import gc
    import tkinter as tk
    import tkinter.filedialog, tkinter.messagebox, tkinter.simpledialog
    from tkinter import ttk
    from PIL import ImageDraw, ImageTk

    rec = Session()  # everything below goes in here, for the support report

    class Recorded:
        """tkinter's messagebox / filedialog / simpledialog: every box's text and answer is recorded.
        Looked up at call time, so the GUI test's stand-ins are used too."""

        def __init__(self, mod):
            self.mod = mod

        def __getattr__(self, name):
            def call(*a, **kw):
                title = kw.get("title", a[0] if a else "")
                text = kw.get("message", kw.get("prompt", a[1] if len(a) > 1 else ""))
                rec.add(
                    "box",
                    "%s [%s] %s" % (name, title, (text or "").replace("\n", " | ")),
                )
                r = getattr(self.mod, name)(*a, **kw)
                if name.startswith("ask"):
                    rec.add("answer", r if isinstance(r, str) and r else repr(r))
                return r

            return call

    filedialog, messagebox, simpledialog = map(
        Recorded, (tkinter.filedialog, tkinter.messagebox, tkinter.simpledialog)
    )

    def Button(parent, text, command, **kw):
        """ttk.Button whose clicks are recorded."""

        def run():
            rec.add("click", text)
            return command()

        return ttk.Button(parent, text=text, command=run, **kw)

    class App:
        def __init__(self, root):
            self.root = root
            self.rec = rec
            self.previous = read_previous_session()
            self.s = load_settings()
            self.q = queue.Queue()
            q = self.q
            # the only logger handed to worker threads: it holds the queue, nothing from Tk
            self.qlog = lambda msg: q.put(("log", msg))
            self.busy = self.loading = self.reporting = False
            self.on_done = None
            self.task_label = ""
            self.last_build = None
            self.ink_after = None
            self.tdir = os.path.join(USER, "work", "templates")
            self.out = os.path.join(USER, "output")
            self.thumbs = {}
            self.actions = []  # widgets disabled while a step runs
            root.title("Tattoo Separator %s" % VERSION)
            root.report_callback_exception = self.callback_error
            root.protocol("WM_DELETE_WINDOW", self.close)

            def button(parent, text, cmd):
                b = Button(parent, text=text, command=cmd)
                self.actions.append(b)
                return b

            # what to do next, in one line ("Step 1: WolvenKit done   Step 2: ...")
            self.guide = ttk.Label(
                root, font=("Segoe UI", 10, "bold"), wraplength=900, justify="left"
            )
            self.guide.pack(fill="x", padx=10, pady=(8, 0))
            setup = ttk.LabelFrame(root, text="Setup (once)")
            setup.pack(fill="x", padx=8, pady=(4, 4))
            self.wk_var, self.tpl_var = tk.StringVar(), tk.StringVar()
            ttk.Label(setup, text="WolvenKit:").grid(
                row=0, column=0, sticky="w", padx=6, pady=3
            )
            ttk.Label(setup, textvariable=self.wk_var).grid(row=0, column=1, sticky="w")
            button(setup, "WolvenKit...", self.choose_wk).grid(
                row=0, column=2, padx=6, sticky="e"
            )
            ttk.Label(setup, text="Fun Tattoos file:").grid(
                row=1, column=0, sticky="w", padx=6, pady=3
            )
            ttk.Label(setup, textvariable=self.tpl_var).grid(
                row=1, column=1, sticky="w"
            )
            tb = ttk.Frame(setup)
            tb.grid(row=1, column=2, padx=6, sticky="e")
            button(tb, "Fun Tattoos file...", self.pick_templates).pack(side="left")
            button(tb, "JSON folder...", lambda: self.pick_templates(folder=True)).pack(
                side="left", padx=(4, 0)
            )
            setup.columnconfigure(1, weight=1)

            sett = ttk.LabelFrame(root, text="Your mod")
            sett.pack(fill="x", padx=8, pady=4)
            ttk.Label(sett, text="Mod name:").pack(side="left", padx=6, pady=4)
            self.prefix_var = tk.StringVar(value=self.s.get("prefix", "mytat"))
            self.prefix_entry = e = ttk.Entry(
                sett, textvariable=self.prefix_var, width=16
            )
            e.pack(side="left")
            e.bind("<Return>", lambda _: self.load_project())
            e.bind("<FocusOut>", lambda _: self.load_project())
            self.actions.append(e)
            ttk.Label(sett, text="(short, lowercase, e.g. mytat)").pack(
                side="left", padx=(4, 20)
            )
            ttk.Label(sett, text="Ink strength:").pack(side="left")
            self.alpha_var = tk.DoubleVar(value=1.0)
            self.alpha_scale = ttk.Scale(
                sett,
                from_=0.3,
                to=1.0,
                variable=self.alpha_var,
                length=160,
                command=self.alpha_changed,
            )
            self.alpha_scale.pack(side="left", padx=4)
            self.actions.append(self.alpha_scale)
            self.alpha_lbl = ttk.Label(sett, width=5)
            self.alpha_lbl.pack(side="left")
            ttk.Label(sett, text="(1.0 full colour, 0.6 faded)").pack(side="left")

            lst = ttk.LabelFrame(root, text="Tattoos")
            lst.pack(fill="both", expand=True, padx=8, pady=4)
            bar = ttk.Frame(lst)
            bar.pack(fill="x", padx=4, pady=4)
            for text, cmd in (
                ("Add picture (PNG)...", self.add_png),
                ("Add from tattoo mod (.archive / .xbm)...", self.add_mod),
                ("Split full-body picture...", self.add_split),
                ("Rename...", self.rename),
                ("Remove", self.remove),
            ):
                button(bar, text, cmd).pack(side="left", padx=(0, 4))
            mid = ttk.Frame(lst)
            mid.pack(fill="both", expand=True, padx=4)
            self.tree = ttk.Treeview(
                mid,
                columns=("name", "part", "pic", "state"),
                show="headings",
                selectmode="browse",
            )
            for c, t, w in (
                ("name", "Name in game", 220),
                ("part", "Body part", 110),
                ("pic", "Picture", 200),
                ("state", "", 140),
            ):
                self.tree.heading(c, text=t)
                self.tree.column(c, width=w, stretch=c != "state")
            self.tree.pack(side="left", fill="both", expand=True)
            sb = ttk.Scrollbar(mid, command=self.tree.yview)
            sb.pack(side="left", fill="y")
            self.tree.configure(yscrollcommand=sb.set)
            self.tree.bind("<<TreeviewSelect>>", lambda _: self.show_preview())
            self.preview = ttk.Label(
                mid, text="(select a tattoo)", anchor="center", width=30
            )
            self.preview.pack(side="left", padx=6)
            ttk.Label(
                lst,
                foreground="#555",
                wraplength=900,
                justify="left",
                text="Tattoos marked 'in built mod' keep their place: they can't be removed or moved, because saves "
                "remember tattoos by position. You can still rename them. New tattoos are always added at the end.",
            ).pack(fill="x", padx=6, pady=(2, 4))

            act = ttk.Frame(root)
            act.pack(fill="x", padx=8, pady=4)
            self.build_btn = button(act, "Build mod", self.build)
            self.build_btn.pack(side="left")
            Button(act, text="Open folder", command=self.open_folder).pack(
                side="left", padx=4
            )
            button(act, "Install to game...", self.install).pack(side="left")
            Button(act, text="Help", command=self.show_help).pack(side="right")
            # not in self.actions: usable while a step runs (a stuck step is when it's needed most)
            Button(act, text="Support report...", command=self.support_report).pack(
                side="right", padx=4
            )
            self.status = ttk.Label(act, text="")
            self.status.pack(side="left", padx=10)

            self.logbox = tk.Text(
                root, height=9, state="disabled", wrap="word", font=("Consolas", 9)
            )
            self.logbox.pack(fill="both", padx=8, pady=(0, 8))

            self.project = None
            self.refresh_setup()
            self.load_project()
            root.after(100, self.poll)
            root.after(300, self.first_start)

        # ---- plumbing (Tk only on this thread; workers talk through self.q)
        def log(self, msg):
            self.q.put(("log", msg))

        def write_log(self, msg):
            self.rec.add("log", msg)
            self.logbox.configure(state="normal")
            self.logbox.insert("end", msg + "\n")
            self.logbox.see("end")
            self.logbox.configure(state="disabled")

        def poll(self):
            # schedule the next poll first: a callback below may open a dialog (nested event loop)
            self.root.after(100, self.poll)
            try:
                while True:
                    kind, val = self.q.get_nowait()
                    if kind == "log":
                        self.write_log(val)
                        continue
                    if kind == "report":  # the support report thread (not a task)
                        self.report_done(val)
                        continue
                    if kind == "progress":
                        self.status.configure(
                            text="Downloading WolvenKit %d%% ..." % (val * 100)
                        )
                        continue
                    done, self.on_done = self.on_done, None
                    self.set_busy(False)
                    label = self.task_label
                    self.rec.add(
                        "step",
                        "%s: %s" % (label, "failed" if kind == "error" else "finished"),
                    )
                    if kind == "error" and label == "Building":
                        self.last_build = "FAILED: " + val.splitlines()[0]
                        self.rec.save()
                    if kind == "error":
                        messagebox.showerror("Tattoo Separator", val)
                    elif done:
                        done(val)
            except queue.Empty:
                pass

        def callback_error(self, exc, val, tb):
            """Any unexpected error in a button or timer: details in the log box, a plain message."""
            self.rec.add("error", "unexpected: %s: %s" % (exc.__name__, val))
            self.write_log("".join(traceback.format_exception(exc, val, tb)))
            messagebox.showerror(
                "Tattoo Separator",
                "Something unexpected went wrong:\n%s\n\nDetails are in the log box at the bottom. "
                "Your tattoo list is saved." % val,
            )

        def set_busy(self, busy, label=""):
            self.busy = busy
            self.status.configure(text=label + " ..." if busy else "")
            self.root.configure(cursor="watch" if busy else "")
            for w in self.actions:
                w.state(["disabled"] if busy else ["!disabled"])

        def task(self, label, fn, done=None):
            """Run fn() in a thread (WolvenKit calls take seconds); done(result) back on this thread.
            fn must not use Tk objects (see _work)."""
            if self.busy:
                messagebox.showinfo(
                    "Busy", "Please wait until the current step is finished."
                )
                return
            self.on_done, self.task_label = done, label
            self.rec.add("step", label + " started")
            self.set_busy(True, label)
            threading.Thread(target=_work, args=(self.q, fn), daemon=True).start()

        def guard(self, fn, *a):
            try:
                return fn(*a)
            except UserError as e:
                messagebox.showerror("Tattoo Separator", str(e))

        def ready(self):
            """Start of every button that changes something: not busy, and the typed mod name is loaded."""
            if self.busy:
                messagebox.showinfo(
                    "Busy", "Please wait until the current step is finished."
                )
                return False
            return self.load_project()

        def wk(self):
            """WolvenKit for a step. Not set up yet: find it, or ask (download / pick). None = not now."""
            if not self.find_wk_quietly():
                self.choose_wk()
                if not self.wk_path():
                    return None
            return WolvenKit(self.wk_path(), self.qlog)

        def close(self):
            if self.busy and not messagebox.askyesno(
                "Close Tattoo Separator",
                "A step is still running. Close anyway?\n\n"
                "The step is stopped. Your tattoo list is kept; just start the step again next time.",
            ):
                return
            stop_running()
            self.rec.add("action", "window closed")
            self.rec.save()
            self.root.destroy()

        # ---- setup
        def refresh_setup(self):
            exe = self.wk_path()
            # the folder, not the exe: its name would only confuse
            self.wk_var.set(
                os.path.dirname(exe) if exe else "not set - click 'WolvenKit...'"
            )
            miss = templates_missing(self.tdir)
            self.tpl_var.set(
                "ready"
                if not miss
                else "not set - click 'Fun Tattoos file...' and pick the Fun Tattoos Angel .archive"
            )
            self.refresh_guide()

        def refresh_guide(self):
            p = self.project
            built = (
                bool(p and p.tattoos and self.built())
                and {t["key"] for t in p.tattoos} <= p.locked()
            )
            steps = (
                ("WolvenKit", self.wk_path(), "click 'WolvenKit...'"),
                (
                    "Fun Tattoos file",
                    not templates_missing(self.tdir),
                    "click 'Fun Tattoos file...'",
                ),
                ("Tattoos", p and p.tattoos, "add tattoos with the buttons below"),
                ("Build", built, "click 'Build mod'"),
            )
            out = []
            for i, (name, ok, todo) in enumerate(steps, 1):
                out.append("Step %d: %s %s" % (i, name, "done" if ok else "- " + todo))
                if not ok:
                    break
            else:
                out.append("Next: click 'Install to game...'")
            self.guide.configure(text="     ".join(out))

        def wk_path(self):
            exe = self.s.get("wolvenkit")
            return exe if exe and os.path.isfile(exe) else None

        def set_wk(self, exe, how):
            self.s["wolvenkit"] = exe
            save_settings(self.s)
            self.refresh_setup()
            self.log("%s %s" % (how, os.path.dirname(exe)))

        def find_wk_quietly(self):
            """Set WolvenKit without asking: the remembered one, our own download, or Outfit Refitter's."""
            if self.wk_path():
                return True
            own = os.path.join(WK_HOME, "WolvenKit.CLI.exe")
            for exe, how in [(own, "Using WolvenKit in")] + [
                (r, "Using the WolvenKit that Outfit Refitter downloaded:")
                for r in REFITTER_WK
            ]:
                if os.path.isfile(exe):
                    self.set_wk(exe, how)
                    return True
            return False

        def first_start(self):
            if not self.busy and not self.find_wk_quietly():
                self.choose_wk()

        def choose_wk(self):
            """Ask once, in plain words: download WolvenKit, or use one the user already has."""
            if self.busy:
                return
            exe = self.wk_path()
            d = tk.Toplevel(self.root)
            d.title("WolvenKit")
            d.transient(self.root)
            d.resizable(False, False)
            text = (
                "The tool needs WolvenKit, a free modding tool (about 45 MB).\n\n"
                "Download it now automatically?"
            )
            if exe:
                text = (
                    "WolvenKit is set up:\n%s\n\nDownload WolvenKit %s again, or use another WolvenKit you "
                    "already have?" % (os.path.dirname(exe), WK_VERSION)
                )
            ttk.Label(d, text=text, wraplength=460, justify="left").pack(
                padx=14, pady=(14, 4), anchor="w"
            )
            ttk.Label(
                d,
                foreground="#555",
                wraplength=460,
                justify="left",
                text="The download comes from WolvenKit's official GitHub page and is checked before use.",
            ).pack(padx=14, pady=(0, 10), anchor="w")
            choice = []
            bb = ttk.Frame(d)
            bb.pack(padx=14, pady=(0, 14), anchor="e")
            for label, c in (
                ("Yes, download it", "download"),
                ("I already have WolvenKit", "pick"),
                ("Not now", None),
            ):
                Button(
                    bb, text=label, command=lambda c=c: (choice.append(c), d.destroy())
                ).pack(side="left", padx=(6, 0))
            d.grab_set()
            self.root.wait_window(d)
            if choice == ["download"]:
                self.download_wk()
            elif choice == ["pick"]:
                self.pick_wk()

        def download_wk(self):
            home, url, log, q = WK_HOME, WK_URL, self.qlog, self.q
            self.task(
                "Downloading WolvenKit",
                lambda: download_wolvenkit(
                    home, url, log, lambda f: q.put(("progress", f))
                ),
                lambda exe: self.set_wk(exe, "WolvenKit set:"),
            )

        def pick_wk(self):
            p = filedialog.askopenfilename(
                title="Pick the WolvenKit program, or any file in your WolvenKit folder",
                filetypes=[("Programs", "*.exe"), ("All files", "*.*")],
            )
            if not p:
                return
            p = os.path.normpath(p)
            exe = find_wk(p)
            if not exe:
                return messagebox.showerror(
                    "Tattoo Separator",
                    "No WolvenKit found in\n%s\n\nPick a file inside the folder you unzipped WolvenKit into. "
                    "(The normal WolvenKit app may not include the part this tool needs.)\n\n"
                    "Easiest: click 'WolvenKit...' and choose 'Yes, download it'."
                    % (p if os.path.isdir(p) else os.path.dirname(p)),
                )
            home, log = WK_HOME, self.qlog
            self.task(
                "Copying WolvenKit",
                lambda: copy_wolvenkit(exe, home, log),
                lambda e: self.set_wk(e, "WolvenKit set:"),
            )

        def pick_templates(self, folder=False):
            if self.busy:
                return
            wk = (
                None if folder else self.guard(self.wk)
            )  # WolvenKit first, then the file
            if not folder and wk is None:
                return
            if folder:
                src = filedialog.askdirectory(
                    title="Folder with the 8 template JSON files"
                )
            else:
                src = filedialog.askopenfilename(
                    title="Pick fun_tattoos_angel_funsix.archive from the Fun Tattoos Angel Body download",
                    filetypes=[("Cyberpunk archive", "*.archive")],
                )
            if not src:
                return
            src, tdir, log = os.path.normpath(src), self.tdir, self.qlog
            self.task(
                "Reading the Fun Tattoos file",
                lambda: import_templates(wk, src, tdir, log),
                lambda _: self.refresh_setup(),
            )

        # ---- project
        def load_project(self):
            """Load the list of the typed mod name. -> True when that list is loaded."""
            if self.busy or self.loading:  # never switch the list under a running step
                return False
            prefix = self.prefix_var.get().strip().lower()
            if prefix != self.prefix_var.get():
                self.prefix_var.set(prefix)
            if self.project and prefix == self.project.prefix:
                return True
            try:
                p = Project(USER, prefix)
            except UserError as e:
                if (
                    self.project
                ):  # back to the loaded name before the box takes the focus
                    self.prefix_var.set(self.project.prefix)
                self.loading = True  # the box's FocusOut must not ask again
                try:
                    messagebox.showerror("Tattoo Separator", str(e))
                finally:
                    self.loading = False
                return False
            if (
                self.project
                and self.project.tattoos
                and not os.path.isfile(os.path.join(p.dir, "list.json"))
            ):
                # new mod name: take the current list along (copied; the old mod stays as it was)
                if messagebox.askyesno(
                    "New mod name",
                    "Start the new mod '%s' with the tattoos from '%s'?\n\n"
                    "Yes = copy the list (the old mod stays as it is)\nNo = start with an empty list"
                    % (prefix, self.project.prefix),
                ):
                    shutil.copytree(self.project.tex, p.tex, dirs_exist_ok=True)
                    p.tattoos = [dict(t) for t in self.project.tattoos]
                    p.alpha = self.project.alpha
                    p.sources = list(self.project.sources)
                p.save()
            self.project = p
            self.rec.add(
                "action", "mod name: %s (%d tattoos)" % (prefix, len(p.tattoos))
            )
            self.s["prefix"] = prefix
            save_settings(self.s)
            self.alpha_var.set(p.alpha)
            self.alpha_lbl.configure(text="%.2f" % p.alpha)
            self.refresh_list()
            return True

        def alpha_changed(self, _=None):
            v = round(self.alpha_var.get(), 2)
            self.alpha_lbl.configure(text="%.2f" % v)
            if self.project and not self.busy:
                self.project.alpha = v
                self.project.save()
                # dragging calls this for every step: record where it stops
                if self.ink_after:
                    self.root.after_cancel(self.ink_after)
                self.ink_after = self.root.after(
                    500, lambda: self.rec.add("action", "ink strength: %.2f" % v)
                )

        def refresh_list(self, select=None):
            self.tree.delete(*self.tree.get_children())
            if not self.project:
                return
            locked = self.project.locked()
            for t in self.project.tattoos:
                self.tree.insert(
                    "",
                    "end",
                    iid=t["key"],
                    values=(
                        t["label"],
                        PART_NAME[t["part"]],
                        t["file"],
                        "in built mod" if t["key"] in locked else "new",
                    ),
                )
            if select:
                self.tree.selection_set(select)
                self.tree.see(select)
            self.show_preview()
            self.refresh_guide()

        def selected(self):
            sel = self.tree.selection()
            return next(
                (t for t in self.project.tattoos if sel and t["key"] == sel[0]), None
            )

        def thumb(self, path, size):
            im = read_picture(path)
            im.thumbnail((size, size))
            bg = Image.new(
                "RGBA", im.size, (200, 190, 180, 255)
            )  # skin-ish backdrop so ink is visible
            bg.alpha_composite(im)
            return bg

        def show_preview(self):
            t = self.selected()
            path = t and (
                self.project.file(t, True)
                or (t["file"].endswith(".png") and self.project.file(t))
            )
            if not path or not os.path.isfile(path):
                self.preview.configure(
                    image="", text="(no preview)" if t else "(select a tattoo)"
                )
                return
            try:
                img = ImageTk.PhotoImage(self.thumb(path, 220))
            except UserError:
                return self.preview.configure(image="", text="(no preview)")
            self.thumbs["sel"] = img
            self.preview.configure(image=img, text="")

        # ---- adding
        def add_png(self):
            if not self.ready():
                return
            p = filedialog.askopenfilename(
                title="Pick a tattoo picture", filetypes=[("PNG picture", "*.png")]
            )
            if p and self.guard(read_picture, p):
                self.offer([(p, p, None, os.path.splitext(os.path.basename(p))[0])])

        def incoming(self):
            """Scratch folder for extracted textures; added tattoos are copied out of it."""
            d = os.path.join(self.project.dir, "incoming")
            shutil.rmtree(d, ignore_errors=True)
            return d

        def read_source(self, p, full=False):
            """Extract the tattoo pictures of a mod's .archive / .xbm in a thread, then offer them."""
            wk = self.guard(self.wk)
            if not wk:
                return
            p, tmp = os.path.normpath(p), self.incoming()
            self.task(
                "Reading " + os.path.basename(p),
                lambda: prepare_source(wk, p, tmp),
                lambda items: self.offer(
                    [(s, pv, "full" if full else r, n) for s, pv, r, n in items],
                    source=p,
                ),
            )

        def add_mod(self):
            if not self.ready():
                return
            p = filedialog.askopenfilename(
                title="Pick a tattoo mod's .archive (or an .xbm from it)",
                filetypes=[("Tattoo mod", "*.archive *.xbm")],
            )
            if p:
                self.read_source(p)

        def add_split(self):
            if not self.ready():
                return
            p = filedialog.askopenfilename(
                title="Pick a full-body tattoo picture (PNG, or v_overlay.xbm / a full-body tattoo mod)",
                filetypes=[("Picture or tattoo mod", "*.png *.xbm *.archive")],
            )
            if not p:
                return
            if p.lower().endswith(".png"):
                if self.guard(read_picture, p):
                    self.offer(
                        [(p, p, "full", os.path.splitext(os.path.basename(p))[0])]
                    )
                return
            self.read_source(p, full=True)

        def offer(self, items, source=None):
            """One dialog per found picture. row 'full' -> split dialog. source: the tattoo mod's .archive,
            remembered when a design from it was added (to warn if it's still installed)."""
            count = len(self.project.tattoos)
            for src, prev, row, name in items:
                origin = os.path.basename(source or src)
                if row == "full":
                    self.split_dialog(prev, name, origin)
                else:
                    self.add_dialog(src, prev, row, name, origin)
            if source and source.lower().endswith(".archive"):
                # split pieces are added by a worker afterwards: busy = a split dialog was confirmed
                name = os.path.basename(source)
                if (
                    len(self.project.tattoos) > count or self.busy
                ) and name not in self.project.sources:
                    self.project.sources.append(name)
                    self.project.save()
            self.refresh_list()

        def add_dialog(self, src, prev, row, name, origin):
            try:
                img = ImageTk.PhotoImage(self.thumb(prev, 200)) if prev else None
            except UserError as e:
                return messagebox.showerror("Tattoo Separator", str(e))
            d = tk.Toplevel(self.root)
            d.title("Add tattoo")
            d.transient(self.root)
            d.grab_set()
            if img:
                d._img = img
                ttk.Label(d, image=img).grid(row=0, column=0, rowspan=4, padx=8, pady=8)
            ttk.Label(d, text=os.path.basename(src)).grid(
                row=0, column=1, columnspan=2, sticky="w", pady=(8, 0)
            )
            ttk.Label(d, text="Name in game:").grid(row=1, column=1, sticky="w", padx=4)
            nv = tk.StringVar(d, value=name.replace("_", " ").title())
            ttk.Entry(d, textvariable=nv, width=28).grid(
                row=1, column=2, padx=4, pady=4
            )
            ttk.Label(d, text="Body part:").grid(row=2, column=1, sticky="w", padx=4)
            choices = [PART_NAME[p["id"]] for p in PARTS] + [
                "Full body (split into Torso + Legs + Chest)"
            ]
            pv = tk.StringVar(d, value=PART_NAME.get(row, ""))
            ttk.Combobox(
                d, textvariable=pv, values=choices, state="readonly", width=40
            ).grid(row=2, column=2, padx=4, pady=4)

            def ok():
                if pv.get().startswith("Full body"):
                    d.destroy()
                    return self.split_dialog(prev, nv.get(), origin)
                part = next((k for k, v in PART_NAME.items() if v == pv.get()), None)
                is_png = src.lower().endswith(".png")
                t = self.guard(
                    self.project.add,
                    nv.get(),
                    part,
                    src,
                    None,
                    None if is_png else prev,
                    origin,
                )
                if t:
                    self.rec.add(
                        "action",
                        "add tattoo: '%s' as %s from %s"
                        % (t["label"], PART_NAME[part], origin),
                    )
                    self.log("Added '%s' (%s)." % (t["label"], PART_NAME[part]))
                    d.destroy()

            bb = ttk.Frame(d)
            bb.grid(row=3, column=1, columnspan=2, sticky="e", padx=4, pady=8)
            Button(bb, text="Add", command=ok).pack(side="left", padx=4)
            Button(bb, text="Cancel", command=d.destroy).pack(side="left")
            self.root.wait_window(d)

        def split_dialog(self, png, name, origin):
            try:
                small = self.thumb(png, 300)
            except UserError as e:
                return messagebox.showerror("Tattoo Separator", str(e))
            S = small.size[0]
            d = tk.Toplevel(self.root)
            d.title("Split full-body picture")
            d.transient(self.root)
            d.grab_set()
            top = ttk.Frame(d)
            top.pack(fill="x", padx=8, pady=8)
            ttk.Label(top, text="Name in game:").pack(side="left")
            nv = tk.StringVar(d, value=name.replace("_", " ").title())
            ttk.Entry(top, textvariable=nv, width=26).pack(side="left", padx=4)
            ttk.Label(top, text="Cut at:").pack(side="left", padx=(16, 0))
            sv = tk.DoubleVar(d, value=0.59)
            ttk.Scale(
                top,
                from_=0.40,
                to=0.80,
                variable=sv,
                length=180,
                command=lambda _: draw(),
            ).pack(side="left", padx=4)
            sl = ttk.Label(top, width=5)
            sl.pack(side="left")
            ttk.Label(
                d,
                foreground="#555",
                wraplength=760,
                justify="left",
                text="Torso is left of the red line, legs right of it. 0.59 fits the Angel body; only change it "
                "if a design gets cut in the wrong place. Chest = the whole picture, uncut.",
            ).pack(fill="x", padx=8)
            body = ttk.Frame(d)
            body.pack(padx=8, pady=8)
            big = ttk.Label(body)
            big.grid(row=0, column=0, rowspan=2, padx=(0, 10))
            cells, use = {}, {}
            for i, part in enumerate(SPLIT_PARTS):
                f = ttk.Frame(body)
                f.grid(row=0, column=1 + i, padx=4, sticky="n")
                cells[part] = ttk.Label(f)
                cells[part].pack()
                use[part] = tk.BooleanVar(d, value=True)
                ttk.Checkbutton(
                    f, text="add as " + PART_NAME[part], variable=use[part]
                ).pack()

            def draw():
                s = round(sv.get(), 2)
                sl.configure(text="%.2f" % s)
                im = small.copy()
                x = round(s * S)
                ImageDraw.Draw(im).line(
                    [(x, 0), (x, im.size[1])], fill=(230, 0, 0, 255), width=2
                )
                d._imgs = [ImageTk.PhotoImage(im)]
                big.configure(image=d._imgs[0])
                for part, piece in split_image(small, s, S).items():
                    piece = piece.resize((150, 150))
                    d._imgs.append(ImageTk.PhotoImage(piece))
                    cells[part].configure(image=d._imgs[-1])

            def ok():
                parts = [p for p in SPLIT_PARTS if use[p].get()]
                label = nv.get().strip()
                if not parts or not label:
                    return messagebox.showerror(
                        "Tattoo Separator",
                        "Give it a name and tick at least one part.",
                        parent=d,
                    )
                s = round(sv.get(), 2)
                d.destroy()
                self.rec.add(
                    "action",
                    "split: '%s' from %s, cut at %.2f, parts: %s"
                    % (label, origin, s, ", ".join(PART_NAME[p] for p in parts)),
                )

                def added(pieces):  # back on the window's thread
                    ts = [
                        self.project.add(label, p, image=pieces[p], origin=origin)
                        for p in parts
                    ]
                    self.log(
                        "Added '%s' as %s."
                        % (label, ", ".join(PART_NAME[t["part"]] for t in ts))
                    )
                    self.refresh_list()

                # the thread only cuts the picture (plain values in, PIL images out)
                self.task(
                    "Splitting",
                    lambda: split_image(read_picture(png), s),
                    lambda pieces: self.guard(added, pieces),
                )

            draw()
            bb = ttk.Frame(d)
            bb.pack(anchor="e", padx=8, pady=(0, 8))
            Button(bb, text="Add", command=ok).pack(side="left", padx=4)
            Button(bb, text="Cancel", command=d.destroy).pack(side="left")
            self.root.wait_window(d)

        def rename(self):
            if not self.ready():
                return
            t = self.selected()
            if not t:
                return messagebox.showinfo(
                    "Rename", "Select a tattoo in the list first."
                )
            n = simpledialog.askstring(
                "Rename", "New name in game:", initialvalue=t["label"], parent=self.root
            )
            old = t["label"]
            if n is not None and self.guard(self.project.rename, t["key"], n) is None:
                if t["label"] != old:  # guard also returns None after an error box
                    self.rec.add("action", "rename: '%s' -> '%s'" % (old, t["label"]))
                self.refresh_list(t["key"])

        def remove(self):
            if not self.ready():
                return
            t = self.selected()
            if not t:
                return messagebox.showinfo(
                    "Remove", "Select a tattoo in the list first."
                )
            if t["key"] not in self.project.locked() and not messagebox.askyesno(
                "Remove", "Remove '%s' from the list?" % t["label"]
            ):
                return
            self.guard(self.project.remove, t["key"])
            if (
                t not in self.project.tattoos
            ):  # not refused (built tattoos can't be removed)
                self.rec.add(
                    "action",
                    "remove: '%s' (%s, source %s)"
                    % (
                        t["label"],
                        PART_NAME[t["part"]],
                        t.get("source") or "not recorded",
                    ),
                )
            self.refresh_list()

        def show_help(self):
            w = tk.Toplevel(self.root)
            w.title("Tattoo Separator - Help")
            w.transient(self.root)
            t = tk.Text(
                w,
                width=84,
                height=34,
                wrap="word",
                font=("Segoe UI", 10),
                padx=10,
                pady=8,
            )
            sb = ttk.Scrollbar(w, command=t.yview)
            t.configure(yscrollcommand=sb.set)
            Button(w, text="Close", command=w.destroy).pack(side="bottom", pady=6)
            sb.pack(side="right", fill="y")
            t.pack(fill="both", expand=True)
            t.insert("end", HELP_TEXT)
            t["state"] = "disabled"
            return w

        # ---- support report
        def report_info(self):
            """Plain values for the report thread (nothing from Tk)."""
            p = self.project
            prof = os.environ.get("USERPROFILE") or os.path.expanduser("~")
            try:
                locked = sorted(p.locked()) if p else []
            except (OSError, ValueError, TypeError, AttributeError):
                locked = []  # damaged lock file: the report's mod part says so
            return {
                "frozen": bool(getattr(sys, "frozen", False)),
                "user": USER,
                "data": DATA,
                "settings": dict(self.s),
                "wk": self.wk_path(),
                "tdir": self.tdir,
                "oodle": OODLE,
                "out": self.out,
                "prefix": p.prefix if p else None,
                "alpha": p.alpha if p else 1.0,
                "tattoos": [dict(t) for t in p.tattoos] if p else [],
                "locked": locked,
                "sources": list(p.sources) if p else [],
                "project_dir": p.dir if p else "",
                "outputs": [
                    p.prefix + "_tattoos.archive",
                    p.prefix + "_tattoos.archive.xl",
                ]
                if p
                else [],
                "last_build": self.last_build,
                "session": self.rec.text(),
                "previous": self.previous,
                "profile": prof,
                "username": os.environ.get("USERNAME") or os.path.basename(prof),
            }

        def support_report(self):
            if self.reporting:
                return
            info = self.report_info()
            self.reporting = True
            q = self.q

            def work():
                try:
                    q.put(("report", ("ok", write_support_report(info))))
                except Exception as e:
                    q.put(("report", ("error", "%s: %s" % (type(e).__name__, e))))

            threading.Thread(target=work, daemon=True).start()

        def report_done(self, res):
            self.reporting = False
            kind, val = res
            if kind == "error":
                self.rec.add("error", "support report: " + val)
                return messagebox.showerror(
                    "Tattoo Separator", "Could not write the support report:\n%s" % val
                )
            self.rec.add("action", "support report saved: " + os.path.basename(val))
            try:
                show_in_explorer(val)
            except Exception as e:
                self.rec.add("error", "could not open Explorer: %s" % e)
            messagebox.showinfo(
                "Support report",
                "Saved. Send this file to the mod author. You can open it first to see what's inside.\n\n"
                + val,
            )

        # ---- build / install
        def built(self):
            """This mod's two files in the output folder, if it was built."""
            n = os.path.join(self.out, self.project.prefix + "_tattoos.archive")
            files = (n, n + ".xl")
            return files if all(map(os.path.isfile, files)) else None

        def build(self):
            if not self.ready():
                return
            wk = self.guard(self.wk)
            if not wk:
                return
            game = not oodle_ok() and (
                self.s.get("game") if is_game_dir(self.s.get("game")) else find_game()
            )
            if game:  # the game is found: copy the file without asking
                try:
                    install_oodle(game)
                    self.s["game"] = game
                    save_settings(self.s)
                    self.log(
                        "Copied oo2ext_7_win64.dll (needed by WolvenKit) from your game: "
                        + game
                    )
                except (UserError, OSError) as e:
                    self.log(
                        "Could not copy oo2ext_7_win64.dll from %s (%s)" % (game, e)
                    )
            if not oodle_ok():
                if not messagebox.askokcancel(
                    "One-time setup",
                    "WolvenKit needs a file from the game (oo2ext_7_win64.dll) to pack textures correctly.\n\n"
                    "The program could not find your game by itself. "
                    "Pick your Cyberpunk 2077 folder next. The file is copied to your user folder; "
                    "nothing in the game is changed.",
                ):
                    return
                g = filedialog.askdirectory(title="Pick the Cyberpunk 2077 folder")
                if not g:
                    return
                self.guard(install_oodle, os.path.normpath(g))
                if not oodle_ok():
                    return
                self.s["game"] = os.path.normpath(g)
                save_settings(self.s)
            p, tdir, out, log = self.project, self.tdir, self.out, self.qlog

            def done(res):
                self.last_build = "OK: " + ", ".join(map(os.path.basename, res))
                self.rec.add("action", "build finished: " + self.last_build)
                self.rec.save()
                self.refresh_list()
                self.log(
                    "Done: %s and %s are in %s" % (*map(os.path.basename, res), out)
                )
                messagebox.showinfo(
                    "Tattoo Separator",
                    "Your mod is ready:\n\n%s\n%s\n\nClick 'Install to game...', or copy both files "
                    "to Cyberpunk 2077\\archive\\pc\\mod\\.\n\n%s" % (*res, REMOVE_OLD),
                )

            self.log("Building %s_tattoos ..." % p.prefix)
            self.rec.add(
                "action",
                "build started: %s, %d tattoos, ink %.2f"
                % (p.prefix, len(p.tattoos), p.alpha),
            )
            self.task("Building", lambda: p.build(wk, tdir, out, log), done)

        def open_folder(self):
            try:
                os.makedirs(self.out, exist_ok=True)
                os.startfile(self.out)
            except OSError as e:
                messagebox.showerror(
                    "Tattoo Separator",
                    "Could not open the folder:\n%s\n\n(%s)" % (self.out, e),
                )

        def install(self):
            if not self.ready():
                return
            files = self.built()
            if not files:
                return messagebox.showinfo(
                    "Install", "Build the mod first (click 'Build mod')."
                )
            g = filedialog.askdirectory(
                title="Pick the Cyberpunk 2077 folder",
                initialdir=self.s.get("game") or find_game() or None,
            )
            if not g:
                return
            mod = self.guard(install, files, os.path.normpath(g))
            if mod:
                self.s["game"] = os.path.normpath(g)
                save_settings(self.s)
                self.log("Installed into " + mod)
                left = still_installed(os.path.normpath(g), self.project.sources)
                self.rec.add(
                    "action",
                    "installed into %s; original tattoo mods still there: %s"
                    % (mod, ", ".join(left) or "none"),
                )
                self.rec.save()
                if left:
                    self.log("Still installed: " + ", ".join(left))
                    messagebox.showwarning(
                        "Installed - remove the old tattoo mods",
                        "Copied both files into\n%s\n\nThese tattoo mods are still installed and will paint over "
                        "your new tattoos:\n  %s\n\nRemove them from archive\\pc\\mod. (Nothing was deleted.)"
                        % (mod, "\n  ".join(left)),
                    )
                else:
                    messagebox.showinfo(
                        "Installed",
                        "Copied both files into\n%s\n\n%s" % (mod, REMOVE_OLD),
                    )

    try:  # sharp text on scaled Windows displays
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = tk.Tk()
    app = App(root)
    if setup:
        setup(root, app)
    if "--smoke" in sys.argv:  # open, draw, close (used by the tests)
        root.after(1500, root.destroy)
    root.mainloop()
    del app, root
    gc.collect()  # free Tk objects here on the main thread, never later in a worker


def log_to_file(path):
    """The windowed .exe has no console (sys.stdout is None): send prints to a file."""
    if sys.stdout is None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        sys.stdout = sys.stderr = open(path, "w", encoding="utf-8", buffering=1)


def main():
    if Image is None:
        msg = "Pillow is missing. Open a command prompt and run:  pip install pillow"
        try:
            import tkinter.messagebox as mb

            mb.showerror("Tattoo Separator", msg)
        except Exception:
            pass
        sys.exit(msg)
    if "--guitest" in sys.argv or "--guitest-close" in sys.argv:
        import guitest

        sys.exit(guitest.main())
    if "--selftest" in sys.argv:
        import argparse

        ap = argparse.ArgumentParser()
        for o in ("--selftest", "--fun", "--arm", "--png", "--body"):
            ap.add_argument(o, required=True)
        ap.add_argument("--wk")
        a = ap.parse_args()
        log_to_file(os.path.join(a.selftest, "selftest.log"))
        try:
            selftest(a)
        except BaseException:
            traceback.print_exc()
            print("SELFTEST FAILED")
            sys.exit(1)
    else:
        run_gui()


if __name__ == "__main__":
    main()
