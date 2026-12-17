# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "Camper Studio"
# description = "Parametric 3D Camper Studio (37 Modules, 12-deg & 0-deg Door Hooks, Embossed Fit Gauges & Custom Generator) inside OrcaSlicer — sends generated STLs & sets straight onto your Prepare build plate."
# author = "noweheere"
# version = "2.3.0"
# ///
"""Camper Door Organizer Generator — Single-file OrcaSlicer Hub Pages plugin by n0w3 / noweheere.

v1.2.0 Highlights:
- Fixes blank/error screen after OrcaSlicer's initial permission prompts via automatic
  `/api/prepare` readiness polling + smooth loading overlay (no manual F5 needed).
- Dedicated orange "Set auf Druckplatte / Send Set to Plate" button in the top bar that
  exports the complete configured set (hook + fit gauge + all modules), safely extracts all
  STLs from the set ZIP, and loads them straight onto the active Prepare build plate in one click.
- Interactive 4-step First-Start Quick Tour (DE/EN) with replayable "? Tour" button.
- Upgrade-safe persistent storage via `orca.host.plugin.storage()`, History picker, graceful
  offline fallback, in-studio toast + 800 ms debounce, and strict HTTPS host allowlist.
"""

from __future__ import annotations

import ctypes
import datetime
import glob
import hashlib
import html
import http.server
import io
import json
import os
import re
import shutil
import socketserver
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import zipfile

import orca


PLUGIN_TAG = "Camper Studio"
PLUGIN_VERSION = "2.3.0"
ALLOWED_EXTERNAL_URLS = frozenset({
    "https://makerworld.com/de/@n0w3",
    "https://www.printables.com/@PierreNowotn_4027015/models",
    "https://www.thingiverse.com/n0w3/designs",
    "https://www.crealitycloud.com/de/user/@n0w3/model",
    "https://thangs.com/designer/n0w3",
    "https://cults3d.com/de/benutzer/n0w3",
    "https://www.makeronline.com/en/model/33-in-1%20Modular%20Campervan%20Door%20Organizer%20Pack%20(3-Y-Rail,%20Ducato%2FJumper%2FBoxer)/862188.html",
    "https://n0w3-camper.pages.dev",
    "https://github.com/noweheere/orca-camper-door-organizer-plugin",
    "https://cloud.orcaslicer.com/app/plugins/shared-plugins/3007fa3d-a9aa-4009-b229-4212c742b6d5",
})
FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<defs><linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">'
    '<stop offset="0%" stop-color="#1e2430"/><stop offset="100%" stop-color="#0f1217"/>'
    '</linearGradient><linearGradient id="ac" x1="0" y1="0" x2="1" y2="1">'
    '<stop offset="0%" stop-color="#fb923c"/><stop offset="100%" stop-color="#ea580c"/>'
    '</linearGradient></defs>'
    '<rect x="2" y="2" width="60" height="60" rx="14" fill="url(#bg)" stroke="url(#ac)" stroke-width="3"/>'
    '<polygon points="48,11 54,14.5 54,21.5 48,25 42,21.5 42,14.5" fill="none" stroke="#14b8a6" stroke-width="2" opacity="0.85"/>'
    '<path d="M12 42V27c0-3.3 2.7-6 6-6h18c2.6 0 4.9 1.6 5.7 4l3.6 7.5c.4.8.7 1.7.7 2.6V42c0 1.7-1.3 3-3 3h-2.2a5.5 5.5 0 0 0-10.6 0H26.8a5.5 5.5 0 0 0-10.6 0H15c-1.7 0-3-1.3-3-3z" fill="url(#ac)"/>'
    '<path d="M29 24.5h6.5c1.3 0 2.5.8 3 2l2.2 4.5H29v-6.5z" fill="#0f1217"/>'
    '<rect x="16" y="24.5" width="10" height="6.5" rx="1.8" fill="#0f1217"/>'
    '<circle cx="21.5" cy="45.5" r="4.2" fill="#0f1217" stroke="#f8fafc" stroke-width="2.2"/>'
    '<circle cx="44.5" cy="45.5" r="4.2" fill="#0f1217" stroke="#f8fafc" stroke-width="2.2"/>'
    '</svg>'
)
FAVICON_DATA_URI = "data:image/svg+xml;utf8," + urllib.parse.quote(FAVICON_SVG)
PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
LOCAL_ASSETS_HTML = os.path.join(PLUGIN_DIR, "assets", "Camper-Studio.html")

ALLOWED_HOSTS = frozenset({"n0w3-camper.pages.dev"})
STUDIO_REMOTE_URL = "https://n0w3-camper.pages.dev/"
STUDIO_VERSION_URL = "https://n0w3-camper.pages.dev/version.json"
MAX_HTML_BYTES = 25 * 1024 * 1024           # 25 MiB cap for studio bundle
MAX_UPLOAD_BYTES = 120 * 1024 * 1024        # 120 MiB cap for generated STL/3MF/ZIP
MAX_SET_UNCOMPRESSED_BYTES = 200 * 1024 * 1024
MAX_SET_FILES = 50
HISTORY_MAX = 30
WM_COPYDATA = 0x004A

DEFAULT_CONFIG = {
    "auto_load_into_plate": True,
    "single_instance_handoff": True,
    "output_dir": "",
    "tour_seen": False,
}


def _require_host_api() -> None:
    missing = []
    if not hasattr(orca, "pages") or not hasattr(orca.pages, "PagesPluginCapabilityBase"):
        missing.append("orca.pages.PagesPluginCapabilityBase")
    for name in ("plugin", "register_capability", "base"):
        if not hasattr(orca, name):
            missing.append("orca." + name)
    if missing:
        raise RuntimeError(
            f"{PLUGIN_TAG} requires OrcaSlicer plugin APIs not present in this build: {', '.join(missing)}."
        )


_require_host_api()


# --------------------------------------------------------------------------- #
# Upgrade-safe storage & safe path helpers
# --------------------------------------------------------------------------- #
def _storage_root() -> str:
    """Prefer OrcaSlicer's persistent plugin storage dir so cache/STLs survive Hub updates."""
    try:
        host = getattr(orca, "host", None)
        p = getattr(host, "plugin", None)
        fn = getattr(p, "storage", None)
        if callable(fn):
            val = fn()
            if val and isinstance(val, (str, os.PathLike)):
                root = os.path.abspath(os.fspath(val))
                os.makedirs(root, exist_ok=True)
                return root
    except Exception:
        pass
    return PLUGIN_DIR


def _cache_html_path() -> str:
    d = os.path.join(_storage_root(), "cache")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "Camper-Studio.html")


def _history_file_path() -> str:
    return os.path.join(_storage_root(), "history.json")


def _output_root(cfg: dict) -> str:
    custom = (cfg.get("output_dir") or "").strip()
    root = os.path.abspath(custom) if custom else os.path.abspath(os.path.join(_storage_root(), "generated"))
    os.makedirs(root, exist_ok=True)
    return root


def _sanitize_filename(name: str, fallback: str = "camper_part.stl") -> str:
    base = os.path.basename((name or "").strip().replace("\\", "/"))
    base = re.sub(r"[^A-Za-z0-9._\- ]+", "_", base).strip(" .")
    if not base:
        base = fallback
    if len(base) > 120:
        stem, ext = os.path.splitext(base)
        base = stem[: 120 - len(ext)] + ext
    return base


def _inside(root: str, path: str) -> bool:
    try:
        r = os.path.abspath(root)
        p = os.path.abspath(path)
        return os.path.commonpath([r, p]) == r
    except Exception:
        return False


def _load_history() -> list[dict]:
    try:
        p = _history_file_path()
        if not os.path.isfile(p):
            return []
        data = json.loads(open(p, "r", encoding="utf-8").read())
        if not isinstance(data, list):
            return []
        return [item for item in data if isinstance(item, dict) and os.path.isfile(item.get("path", ""))][:HISTORY_MAX]
    except Exception:
        return []


def _save_history(items: list[dict]) -> None:
    try:
        p = _history_file_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        part = p + ".part"
        with open(part, "w", encoding="utf-8") as f:
            json.dump(items[:HISTORY_MAX], f, indent=2)
        os.replace(part, p)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# Strict HTTPS allowlist fetcher
# --------------------------------------------------------------------------- #
def _assert_allowed_url(url: str) -> None:
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in ALLOWED_HOSTS:
        raise RuntimeError(f"Blocked non-allowlisted URL: {url}")


class _AllowlistRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        _assert_allowed_url(target)
        return super().redirect_request(req, fp, code, msg, headers, target)


def _cache_meta_path() -> str:
    d = os.path.join(_storage_root(), "cache")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "Camper-Studio.meta.json")


def _load_cache_sha() -> str:
    try:
        p = _cache_meta_path()
        if os.path.isfile(p):
            return str(json.loads(open(p, "r", encoding="utf-8").read()).get("sha256") or "")
    except Exception:
        pass
    return ""


def _save_cache_sha(sha: str) -> None:
    try:
        p = _cache_meta_path()
        part = p + ".part"
        with open(part, "w", encoding="utf-8") as f:
            json.dump({"sha256": sha, "ts": int(time.time())}, f)
        os.replace(part, p)
    except Exception:
        pass


def _fetch_remote_sha(timeout: float = 4.0) -> str:
    _assert_allowed_url(STUDIO_VERSION_URL)
    ctx = ssl.create_default_context()
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ctx),
        _AllowlistRedirectHandler(),
    )
    req = urllib.request.Request(
        STUDIO_VERSION_URL,
        headers={
            "User-Agent": f"OrcaSlicer-CamperDoorOrganizer/{PLUGIN_VERSION}",
            "Accept": "application/json",
        },
    )
    with opener.open(req, timeout=timeout) as resp:
        _assert_allowed_url(resp.geturl())
        data = json.loads(resp.read(4096).decode("utf-8", errors="replace"))
        return str(data.get("sha256") or "").strip()


def _fetch_remote_studio_html(timeout: float = 30.0) -> bytes:
    _assert_allowed_url(STUDIO_REMOTE_URL)
    ctx = ssl.create_default_context()
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ctx),
        _AllowlistRedirectHandler(),
    )
    req = urllib.request.Request(
        STUDIO_REMOTE_URL,
        headers={
            "User-Agent": f"OrcaSlicer-CamperDoorOrganizer/{PLUGIN_VERSION}",
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        },
    )
    with opener.open(req, timeout=timeout) as resp:
        _assert_allowed_url(resp.geturl())
        chunks = []
        total = 0
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_HTML_BYTES:
                raise RuntimeError("Studio bundle exceeded maximum allowed size.")
            chunks.append(chunk)
        data = b"".join(chunks)
    if b"<html" not in data[:4096].lower():
        raise RuntimeError("Unexpected response from n0w3-camper.pages.dev (not HTML).")
    cache_path = _cache_html_path()
    part = cache_path + ".part"
    with open(part, "wb") as f:
        f.write(data)
    os.replace(part, cache_path)
    _save_cache_sha(hashlib.sha256(data).hexdigest())
    return data


# --------------------------------------------------------------------------- #
# Cross-platform OrcaSlicer build-plate handoff
# --------------------------------------------------------------------------- #
def _escape_strings_cstyle(items: list[str]) -> str:
    out = []
    for text in items:
        if any(c in text for c in ('"', ";", "\n", "\\", " ")):
            body = []
            for ch in text:
                if ch in ('"', "\\", ";"):
                    body.append("\\" + ch)
                elif ch == "\n":
                    body.append("\\n")
                else:
                    body.append(ch)
            out.append('"' + "".join(body) + '"')
        else:
            out.append(text)
    return ";".join(out)


def _host_executable() -> str:
    if sys.platform.startswith("win"):
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            buf = ctypes.create_unicode_buffer(32768)
            n = k32.GetModuleFileNameW(None, buf, len(buf))
            if n > 0:
                return buf.value
        except Exception:
            pass
    elif sys.platform.startswith("linux"):
        appimage = os.environ.get("APPIMAGE")
        if appimage and os.path.isfile(appimage):
            return appimage
        try:
            exe = os.readlink("/proc/self/exe")
            if exe and os.path.isfile(exe):
                return exe
        except Exception:
            pass
    return sys.executable or ""


def _win_main_window():
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    user32.GetPropW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    user32.GetPropW.restype = ctypes.c_void_p
    user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    user32.IsWindowVisible.argtypes = [ctypes.c_void_p]

    enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    our_pid = kernel32.GetCurrentProcessId()
    found = []

    def callback(hwnd, _lparam):
        pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value != our_pid:
            return True
        buf = ctypes.create_unicode_buffer(256)
        if user32.GetClassNameW(hwnd, buf, 256) == 0 or buf.value != "wxWindowNR":
            return True
        if not user32.GetPropW(hwnd, "Instance_Hash_Minor") or not user32.GetPropW(hwnd, "Instance_Hash_Major"):
            return True
        if not user32.IsWindowVisible(hwnd):
            return True
        found.append(hwnd)
        return False

    user32.EnumWindows(enum_proc(callback), 0)
    return found[0] if found else None


class _COPYDATASTRUCT(ctypes.Structure):
    _fields_ = [
        ("dwData", ctypes.c_void_p),
        ("cbData", ctypes.c_ulong),
        ("lpData", ctypes.c_void_p),
    ]


def _load_into_running_window(paths: str | list[str]) -> bool:
    if not sys.platform.startswith("win"):
        return False
    hwnd = _win_main_window()
    if not hwnd:
        return False
    path_list = [paths] if isinstance(paths, str) else list(paths)
    if not path_list:
        return False
    payload = _escape_strings_cstyle([_host_executable() or "orca-slicer", *path_list])
    buf = ctypes.create_unicode_buffer(payload)
    data = _COPYDATASTRUCT(
        1,
        ctypes.sizeof(ctypes.c_wchar) * (len(payload) + 1),
        ctypes.cast(buf, ctypes.c_void_p),
    )
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
    user32.SendMessageW(hwnd, WM_COPYDATA, None, ctypes.byref(data))
    return True


def _child_environment():
    if not sys.platform.startswith("linux") or not os.environ.get("APPIMAGE"):
        return None, None
    env = dict(os.environ)
    for k in ("APPIMAGE", "APPDIR", "LD_LIBRARY_PATH", "LD_PRELOAD", "UNION_PRELOAD"):
        env.pop(k, None)
    owd = os.environ.get("OWD") or ""
    return env, (owd if owd and os.path.isdir(owd) else None)


def open_in_orca(paths: str | list[str], root: str, single_instance: bool = True) -> str:
    raw_list = [paths] if isinstance(paths, str) else list(paths)
    abs_list = []
    for p in raw_list:
        ap = os.path.abspath(p)
        if not _inside(root, ap) or not os.path.isfile(ap):
            raise RuntimeError("Refused to open a file outside the plugin output folder.")
        abs_list.append(ap)
    if not abs_list:
        raise RuntimeError("No valid model files to load.")
    if single_instance:
        try:
            if _load_into_running_window(abs_list):
                return "window"
        except Exception:
            pass
    exe = _host_executable()
    if not exe or not os.path.isfile(exe) or "python" in os.path.basename(exe).lower():
        raise RuntimeError("Could not resolve OrcaSlicer executable.")
    flag = "--single-instance" if single_instance else "--no-single-instance"
    env, cwd = _child_environment()
    subprocess.Popen([exe, flag, *abs_list], shell=False, close_fds=True, env=env, cwd=cwd)
    return exe


# Fixed allowlist of desktop slicers + CAD apps (never accepts arbitrary paths from JS)
DESKTOP_APP_SPECS = (
    ("orca", "OrcaSlicer / OrcaMCP", (), (), ()),
    (
        "creality",
        "Creality Print",
        (
            r"C:\Program Files\Creality\Creality Print*\CrealityPrint.exe",
            r"C:\Program Files\Creality Print*\CrealityPrint.exe",
            r"%LOCALAPPDATA%\Programs\Creality*\CrealityPrint.exe",
        ),
        ("/Applications/Creality Print*.app",),
        ("creality-print", "CrealityPrint"),
    ),
    (
        "bambu",
        "Bambu Studio",
        (
            r"C:\Program Files\Bambu Studio\bambu-studio.exe",
            r"%LOCALAPPDATA%\Programs\Bambu Studio\bambu-studio.exe",
        ),
        ("/Applications/BambuStudio.app",),
        ("bambu-studio",),
    ),
    (
        "anycubic",
        "Anycubic Slicer Next",
        (
            r"C:\Program Files\AnycubicSlicerNext\AnycubicSlicerNext.exe",
            r"C:\Program Files\Anycubic*\AnycubicSlicer*.exe",
            r"%LOCALAPPDATA%\Programs\Anycubic*\AnycubicSlicer*.exe",
        ),
        ("/Applications/AnycubicSlicerNext.app",),
        ("anycubic-slicer-next", "AnycubicSlicerNext"),
    ),
    (
        "prusa",
        "PrusaSlicer",
        (
            r"C:\Program Files\Prusa3D\PrusaSlicer\prusa-slicer.exe",
            r"C:\Program Files\PrusaSlicer\prusa-slicer.exe",
        ),
        ("/Applications/Original Prusa Drivers/PrusaSlicer.app", "/Applications/PrusaSlicer.app"),
        ("prusa-slicer",),
    ),
    (
        "solidcraft",
        "SolidCraft",
        (
            r"C:\Program Files\SolidCraft\solidcraft.exe",
            r"%LOCALAPPDATA%\Programs\SolidCraft\solidcraft.exe",
            r"%LOCALAPPDATA%\SolidCraft\solidcraft.exe",
        ),
        ("/Applications/SolidCraft.app",),
        ("solidcraft",),
    ),
)


def _find_app_executable(win_globs: tuple, mac_globs: tuple, linux_bins: tuple) -> str:
    if sys.platform.startswith("win"):
        for pattern in win_globs:
            expanded = os.path.expandvars(pattern)
            matches = sorted(glob.glob(expanded), reverse=True)
            for m in matches:
                if os.path.isfile(m):
                    return m
    elif sys.platform == "darwin":
        for pattern in mac_globs:
            matches = sorted(glob.glob(os.path.expanduser(pattern)), reverse=True)
            for m in matches:
                if os.path.exists(m):
                    return m
    else:
        for cmd in linux_bins:
            found = shutil.which(cmd)
            if found:
                return found
    return ""


def detect_desktop_apps() -> list[dict]:
    out = []
    for app_id, name, win_globs, mac_globs, linux_bins in DESKTOP_APP_SPECS:
        if app_id == "orca":
            out.append({"id": app_id, "name": name, "installed": True, "exe": _host_executable()})
        else:
            exe = _find_app_executable(win_globs, mac_globs, linux_bins)
            out.append({"id": app_id, "name": name, "installed": bool(exe), "exe": exe})
    return out


def desktop_apps_public() -> list[dict]:
    return [{"id": a["id"], "name": a["name"], "installed": bool(a["installed"])} for a in detect_desktop_apps()]


def open_in_desktop_app(
    app_id: str,
    paths: str | list[str],
    root: str,
    single_instance: bool = True,
) -> tuple[str, str]:
    app_key = (app_id or "orca").strip().lower()
    apps_by_id = {a["id"]: a for a in detect_desktop_apps()}
    if app_key not in apps_by_id:
        raise RuntimeError(f"Unsupported desktop app: {app_key}")
    app_info = apps_by_id[app_key]
    if app_key == "orca":
        res = open_in_orca(paths, root, single_instance=single_instance)
        return app_info["name"], res

    raw_list = [paths] if isinstance(paths, str) else list(paths)
    abs_list = []
    for p in raw_list:
        ap = os.path.abspath(p)
        if not _inside(root, ap) or not os.path.isfile(ap):
            raise RuntimeError("Refused to open a file outside the plugin output folder.")
        abs_list.append(ap)
    if not abs_list:
        raise RuntimeError("No valid model files to load.")

    exe = app_info.get("exe") or ""
    if not exe or not os.path.exists(exe):
        raise RuntimeError(f"{app_info['name']} wurde auf diesem PC nicht gefunden / not installed.")

    if sys.platform == "darwin" and exe.endswith(".app"):
        subprocess.Popen(["open", "-a", exe, *abs_list], shell=False, close_fds=True)
    else:
        env, cwd = _child_environment()
        subprocess.Popen([exe, *abs_list], shell=False, close_fds=True, env=env, cwd=cwd)
    return app_info["name"], exe


def reveal_folder(folder: str) -> None:
    folder = os.path.abspath(folder)
    os.makedirs(folder, exist_ok=True)
    if sys.platform.startswith("win"):
        os.startfile(folder)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", folder], shell=False)
    else:
        subprocess.Popen(["xdg-open", folder], shell=False)


# --------------------------------------------------------------------------- #
# JS download-interception bridge + in-studio toast injected into Camper Studio
# --------------------------------------------------------------------------- #
INJECTED_BRIDGE_SCRIPT = r"""
<script id="orcaslicer-camper-bridge">
(function () {
  const blobRegistry = new Map();
  const origCreateObjectURL = URL.createObjectURL.bind(URL);
  const origRevokeObjectURL = URL.revokeObjectURL.bind(URL);
  let lastExportKey = "";
  let lastExportTs = 0;
  let forceLoadNextSet = false;
  let forceLoadNextPart = false;
  let nextTargetApp = "orca";

  URL.createObjectURL = function (obj) {
    const url = origCreateObjectURL(obj);
    if (obj instanceof Blob) blobRegistry.set(url, obj);
    return url;
  };

  URL.revokeObjectURL = function (url) {
    setTimeout(() => blobRegistry.delete(url), 15000);
    return origRevokeObjectURL(url);
  };

  function showToast(text, isErr) {
    let el = document.getElementById("orca-bridge-toast");
    if (!el) {
      el = document.createElement("div");
      el.id = "orca-bridge-toast";
      el.style.cssText =
        "position:fixed;right:16px;bottom:16px;z-index:2147483647;max-width:400px;" +
        "padding:10px 14px;border-radius:10px;font:600 13px/1.35 system-ui,sans-serif;" +
        "box-shadow:0 10px 28px rgba(0,0,0,.45);transition:opacity .25s ease;pointer-events:none;";
      document.body.appendChild(el);
    }
    el.style.background = isErr ? "#7f1d1d" : "#064e3b";
    el.style.color = isErr ? "#fecaca" : "#d1fae5";
    el.style.border = isErr ? "1px solid #ef4444" : "1px solid #10b981";
    el.textContent = text;
    el.style.opacity = "1";
    clearTimeout(el._timer);
    el._timer = setTimeout(() => { el.style.opacity = "0"; }, 4500);
  }

  function notifyParent(payload) {
    try {
      window.parent.postMessage(Object.assign({ source: "camper-studio-bridge" }, payload), "*");
    } catch (e) {}
  }

  // Expose native OrcaSlicer Bridge directly to Camper Studio (zero duplicate UI!)
  const bridge = {
    autoLoad: true,
    tourSeen: false,
    history: [],
    apps: [],
    openFolder() { notifyParent({ event: "orca_cmd", payload: { command: "open_folder" } }); },
    toggleAutoLoad() {
      bridge.autoLoad = !bridge.autoLoad;
      notifyParent({ event: "orca_cmd", payload: { command: "set_auto_load", enabled: bridge.autoLoad } });
      window.dispatchEvent(new Event("orca-bridge-updated"));
    },
    refreshStudio() {
      showToast("Suche Studio-Update (n0w3-camper.pages.dev)...", false);
      notifyParent({ event: "orca_cmd", payload: { command: "refresh" } });
    },
    exportToApp(appId, kind) {
      nextTargetApp = String(appId || "orca");
      const wantPart = kind === "part";
      const btn = document.getElementById(wantPart ? "export" : "set");
      if (btn && !btn.disabled) {
        if (wantPart) forceLoadNextPart = true;
        else forceLoadNextSet = true;
        btn.click();
        return;
      }
      nextTargetApp = "orca";
      forceLoadNextSet = false;
      forceLoadNextPart = false;
      const msg = "Export noch nicht bereit (3D-Vorschau abwarten oder Modulüberlappung prüfen).";
      showToast("✗ " + msg, true);
    },
    loadPath(path, appId) {
      notifyParent({ event: "orca_cmd", payload: { command: "load_path", path, app: appId || "orca" } });
    },
    openExternal(url) { notifyParent({ event: "orca_cmd", payload: { command: "open_external", url } }); },
    markTourSeen() {
      bridge.tourSeen = true;
      notifyParent({ event: "orca_cmd", payload: { command: "set_tour_seen" } });
    }
  };
  window.__ORCA_BRIDGE__ = bridge;

  // Listen for state/commands from the Orca outer wrapper
  window.addEventListener("message", function (ev) {
    const d = ev.data || {};
    if (d.target !== "camper-studio-bridge") return;
    if (d.command === "orca_state") {
      if (typeof d.auto_load === "boolean") bridge.autoLoad = d.auto_load;
      if (typeof d.tour_seen === "boolean") bridge.tourSeen = d.tour_seen;
      if (Array.isArray(d.history)) bridge.history = d.history;
      if (Array.isArray(d.apps)) bridge.apps = d.apps;
      window.dispatchEvent(new Event("orca-bridge-updated"));
      return;
    }
    if (d.command === "orca_toast") {
      showToast(d.text || "", d.kind === "err");
      return;
    }
    if (d.command === "trigger_set_export") {
      const setBtn = document.getElementById("set");
      if (setBtn && !setBtn.disabled) {
        forceLoadNextSet = true;
        setBtn.click();
        return;
      }
      const expBtn = document.getElementById("export");
      if (expBtn && !expBtn.disabled) {
        expBtn.click();
        return;
      }
      const msg = "Set cannot be exported yet (check module overlap or wait for 3D preview).";
      showToast("✗ " + msg, true);
      notifyParent({ event: "error", error: msg });
    }
  });

  const origAnchorClick = HTMLAnchorElement.prototype.click;
  HTMLAnchorElement.prototype.click = function () {
    try {
      const filename = (this.getAttribute("download") || this.download || "").trim();
      const href = this.getAttribute("href") || this.href || "";
      if (filename && href.startsWith("blob:") && blobRegistry.has(href)) {
        const blob = blobRegistry.get(href);
        const now = Date.now();
        const key = filename + ":" + blob.size;
        if (key === lastExportKey && (now - lastExportTs) < 800) {
          return; // 800 ms debounce against accidental double-click
        }
        lastExportKey = key;
        lastExportTs = now;

        const lower = filename.toLowerCase();
        const isModel = lower.endsWith(".stl") || lower.endsWith(".3mf") || lower.endsWith(".obj") || lower.endsWith(".step");
        const isZip = lower.endsWith(".zip");
        const forceFlag = (forceLoadNextSet || forceLoadNextPart) ? "1" : "0";
        const targetApp = nextTargetApp || "orca";
        forceLoadNextSet = false;
        forceLoadNextPart = false;
        nextTargetApp = "orca";

        const endpoint = isZip
          ? "/api/load_set?name=" + encodeURIComponent(filename) + "&force=" + forceFlag + "&app=" + encodeURIComponent(targetApp)
          : isModel
            ? "/api/load_model?name=" + encodeURIComponent(filename) + "&force=" + forceFlag + "&app=" + encodeURIComponent(targetApp)
            : "/api/save_file?name=" + encodeURIComponent(filename);

        notifyParent({
          event: "progress",
          filename,
          text: isZip
            ? ("Extracting & sending set (" + filename + ") -> " + targetApp + "...")
            : isModel
              ? ("Sending " + filename + " -> " + targetApp + "...")
              : ("Saving " + filename + "...")
        });

        fetch(endpoint, {
          method: "POST",
          headers: { "Content-Type": "application/octet-stream" },
          body: blob
        })
          .then(r => r.json())
          .then(res => {
            if (res && res.ok) {
              const appLabel = res.app_name || "OrcaSlicer";
              if (isZip) {
                const cnt = res.count || 0;
                const msg = res.loaded
                  ? ("✓ Set (" + cnt + " STLs) -> " + appLabel + "!")
                  : ("✓ Set saved (" + cnt + " STLs)");
                showToast(msg, false);
                notifyParent({
                  event: "set_saved",
                  filename: res.filename,
                  count: cnt,
                  filenames: res.filenames || [],
                  loaded: !!res.loaded,
                  size_kb: res.size_kb,
                  history: res.history || []
                });
              } else {
                const msg = isModel
                  ? (res.loaded ? ("✓ " + res.filename + " -> " + appLabel + "!") : ("✓ Saved " + res.filename))
                  : ("✓ Saved " + res.filename);
                showToast(msg, false);
                notifyParent({
                  event: "saved",
                  filename: res.filename,
                  path: res.path,
                  loaded: !!res.loaded,
                  is_model: isModel,
                  size_kb: res.size_kb,
                  history: res.history || []
                });
              }
            } else {
              const err = (res && res.error) || "Export failed";
              showToast("✗ " + err, true);
              notifyParent({ event: "error", filename, error: err });
            }
          })
          .catch(err => {
            showToast("✗ " + String(err), true);
            notifyParent({ event: "error", filename, error: String(err) });
          });
        return;
      }
    } catch (err) {
      showToast("✗ " + String(err), true);
      notifyParent({ event: "error", error: String(err) });
    }
    return origAnchorClick.apply(this, arguments);
  };

  notifyParent({ event: "bridge_ready" });
})();
</script>
"""


# --------------------------------------------------------------------------- #
# Localhost-only HTTP server serving cached/fetched Camper Studio + STL API
# --------------------------------------------------------------------------- #
class _ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _LocalStudioServer:
    def __init__(self, page_ref):
        self.page_ref = page_ref
        self.server = None
        self.port = 0
        self.lock = threading.Lock()
        self._cached_patched_bytes = None
        self._cached_source = ""
        self._last_refresh_warning = ""
        self._startup_checked = False

    def ensure_started(self) -> int:
        with self.lock:
            if self.server is not None and self.port:
                return self.port
            owner = self

            class Handler(http.server.BaseHTTPRequestHandler):
                def log_message(self, fmt, *args):
                    pass

                def _send_cors_headers(self):
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                    self.send_header("Access-Control-Allow-Headers", "Content-Type")
                    self.send_header("Access-Control-Allow-Private-Network", "true")

                def do_OPTIONS(self):
                    self.send_response(204)
                    self._send_cors_headers()
                    self.send_header("Content-Length", "0")
                    self.end_headers()

                def _send_json(self, status: int, obj: dict):
                    raw = json.dumps(obj).encode("utf-8")
                    self.send_response(status)
                    self._send_cors_headers()
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self):
                    parsed = urllib.parse.urlparse(self.path)
                    qs = urllib.parse.parse_qs(parsed.query)
                    if parsed.path in ("/favicon.ico", "/favicon.svg"):
                        raw_svg = FAVICON_SVG.encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
                        self.send_header("Content-Length", str(len(raw_svg)))
                        self.send_header("Cache-Control", "public, max-age=86400")
                        self.end_headers()
                        self.wfile.write(raw_svg)
                        return
                    if parsed.path == "/api/meta":
                        self._send_json(200, owner.meta_info())
                        return
                    if parsed.path == "/api/prepare":
                        try:
                            owner.get_patched_html(force_refresh=False)
                            self._send_json(200, {"ok": True, "meta": owner.meta_info()})
                        except Exception as exc:
                            self._send_json(200, {"ok": False, "error": str(exc)})
                        return
                    force_refresh = (qs.get("refresh") or ["0"])[0] == "1"
                    if parsed.path in ("/", "/index.html", "/Camper-Studio.html"):
                        try:
                            body = owner.get_patched_html(force_refresh=force_refresh)
                        except Exception as exc:
                            err_html = (
                                "<html><body style='background:#14171c;color:#e5e7eb;font-family:sans-serif;padding:28px'>"
                                "<h2>Camper Door Organizer — Retrying...</h2>"
                                "<p>Waiting for permissions / network to cache "
                                "<code>https://n0w3-camper.pages.dev/</code>.</p>"
                                f"<pre style='color:#f87171'>{html.escape(str(exc))}</pre>"
                                "<button onclick='location.reload()' style='background:#ea580c;color:#fff;border:0;"
                                "padding:8px 14px;border-radius:6px;cursor:pointer;font-weight:600'>Retry now</button>"
                                "<script>setTimeout(()=>location.reload(), 2000);</script>"
                                "</body></html>"
                            ).encode("utf-8")
                            self.send_response(502)
                            self.send_header("Content-Type", "text/html; charset=utf-8")
                            self.send_header("Content-Length", str(len(err_html)))
                            self.end_headers()
                            self.wfile.write(err_html)
                            return
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    self.send_response(404)
                    self.end_headers()

                def do_POST(self):
                    parsed = urllib.parse.urlparse(self.path)
                    if parsed.path == "/api/refresh":
                        try:
                            owner.get_patched_html(force_refresh=True)
                            self._send_json(200, {"ok": True, "meta": owner.meta_info()})
                        except Exception as exc:
                            self._send_json(200, {"ok": False, "error": str(exc), "meta": owner.meta_info()})
                        return
                    if parsed.path == "/api/load_set":
                        try:
                            length = int(self.headers.get("Content-Length") or "0")
                            if length <= 0 or length > MAX_UPLOAD_BYTES:
                                self._send_json(400, {"ok": False, "error": f"Invalid set size: {length} bytes"})
                                return
                            qs = urllib.parse.parse_qs(parsed.query)
                            raw_name = (qs.get("name") or ["n0w3-Camper.zip"])[0]
                            force_load = (qs.get("force") or ["0"])[0] == "1"
                            target_app = (qs.get("app") or ["orca"])[0].strip().lower()
                            zip_fname = _sanitize_filename(raw_name)
                            payload = self.rfile.read(length)

                            cfg = owner.page_ref.current_config()
                            root = _output_root(cfg)
                            zip_dest = os.path.abspath(os.path.join(root, zip_fname))
                            if not _inside(root, zip_dest):
                                raise RuntimeError("Invalid destination path")
                            with open(zip_dest + ".part", "wb") as f:
                                f.write(payload)
                            os.replace(zip_dest + ".part", zip_dest)

                            ts_tag = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
                            set_dir = os.path.abspath(os.path.join(root, f"set_{ts_tag}"))
                            if not _inside(root, set_dir):
                                raise RuntimeError("Invalid set directory")
                            os.makedirs(set_dir, exist_ok=True)

                            extracted_paths = []
                            extracted_names = []
                            total_uncompressed = 0
                            with zipfile.ZipFile(io.BytesIO(payload), "r") as zf:
                                infos = zf.infolist()
                                if len(infos) > MAX_SET_FILES:
                                    raise RuntimeError(f"ZIP contains too many files ({len(infos)}).")
                                for info in infos:
                                    if info.is_dir():
                                        continue
                                    base = os.path.basename(info.filename.replace("\\", "/"))
                                    if not base:
                                        continue
                                    low = base.lower()
                                    if not low.endswith((".stl", ".3mf", ".obj", ".step")):
                                        continue
                                    safe_part = _sanitize_filename(base)
                                    data = zf.read(info)
                                    total_uncompressed += len(data)
                                    if total_uncompressed > MAX_SET_UNCOMPRESSED_BYTES:
                                        raise RuntimeError("Uncompressed set exceeds safety limit.")
                                    part_dest = os.path.abspath(os.path.join(set_dir, safe_part))
                                    if not _inside(root, part_dest):
                                        raise RuntimeError("Invalid extracted path")
                                    with open(part_dest + ".part", "wb") as pf:
                                        pf.write(data)
                                    os.replace(part_dest + ".part", part_dest)
                                    extracted_paths.append(part_dest)
                                    extracted_names.append(safe_part)

                            if not extracted_paths:
                                raise RuntimeError("No STL/3MF models found inside the exported set ZIP.")

                            loaded = False
                            app_name = "OrcaSlicer / OrcaMCP"
                            if force_load or target_app != "orca" or cfg.get("auto_load_into_plate", True):
                                app_name, _ = open_in_desktop_app(
                                    target_app,
                                    extracted_paths,
                                    root,
                                    single_instance=bool(cfg.get("single_instance_handoff", True)),
                                )
                                loaded = True

                            hist = []
                            for p_path, p_name in zip(extracted_paths, extracted_names):
                                kb = round(os.path.getsize(p_path) / 1024.0, 1)
                                hist = owner.page_ref.record_history(p_path, p_name, kb)

                            self._send_json(
                                200,
                                {
                                    "ok": True,
                                    "filename": zip_fname,
                                    "count": len(extracted_paths),
                                    "filenames": extracted_names,
                                    "loaded": loaded,
                                    "app": target_app,
                                    "app_name": app_name,
                                    "size_kb": round(len(payload) / 1024.0, 1),
                                    "history": hist,
                                },
                            )
                        except Exception as exc:
                            self._send_json(500, {"ok": False, "error": str(exc)})
                        return
                    if parsed.path not in ("/api/load_model", "/api/save_file"):
                        self._send_json(404, {"ok": False, "error": "Not found"})
                        return
                    try:
                        length = int(self.headers.get("Content-Length") or "0")
                        if length <= 0 or length > MAX_UPLOAD_BYTES:
                            self._send_json(400, {"ok": False, "error": f"Invalid file size: {length} bytes"})
                            return
                        qs = urllib.parse.parse_qs(parsed.query)
                        raw_name = (qs.get("name") or ["camper_part.stl"])[0]
                        force_load = (qs.get("force") or ["0"])[0] == "1"
                        target_app = (qs.get("app") or ["orca"])[0].strip().lower()
                        fname = _sanitize_filename(raw_name)
                        payload = self.rfile.read(length)

                        cfg = owner.page_ref.current_config()
                        root = _output_root(cfg)
                        dest = os.path.abspath(os.path.join(root, fname))
                        if not _inside(root, dest):
                            raise RuntimeError("Invalid destination path")

                        part_path = dest + ".part"
                        with open(part_path, "wb") as f:
                            f.write(payload)
                        os.replace(part_path, dest)

                        loaded = False
                        app_name = "OrcaSlicer / OrcaMCP"
                        if parsed.path == "/api/load_model" and (
                            force_load or target_app != "orca" or cfg.get("auto_load_into_plate", True)
                        ):
                            app_name, _ = open_in_desktop_app(
                                target_app,
                                dest,
                                root,
                                single_instance=bool(cfg.get("single_instance_handoff", True)),
                            )
                            loaded = True

                        hist = owner.page_ref.record_history(dest, fname, round(len(payload) / 1024.0, 1))
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "filename": fname,
                                "path": dest,
                                "loaded": loaded,
                                "app": target_app,
                                "app_name": app_name,
                                "size_kb": round(len(payload) / 1024.0, 1),
                                "history": hist,
                            },
                        )
                    except Exception as exc:
                        self._send_json(500, {"ok": False, "error": str(exc)})

            srv = _ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            self.port = srv.server_address[1]
            self.server = srv
            t = threading.Thread(target=srv.serve_forever, name="CamperStudioHTTP", daemon=True)
            t.start()
            return self.port

    def meta_info(self) -> dict:
        cache_path = _cache_html_path()
        mtime_str = ""
        if os.path.isfile(cache_path):
            ts = datetime.datetime.fromtimestamp(os.path.getmtime(cache_path))
            mtime_str = ts.strftime("%Y-%m-%d %H:%M")
        return {
            "version": PLUGIN_VERSION,
            "source": self._cached_source or ("cache" if os.path.isfile(cache_path) else "remote"),
            "cached_at": mtime_str,
            "warning": self._last_refresh_warning,
        }

    def _patch(self, raw_bytes: bytes) -> bytes:
        text = raw_bytes.decode("utf-8", errors="replace")
        lower = text.lower()
        # Inject BEFORE the main <script> bundle so window.__ORCA_BRIDGE__ exists at studio boot!
        idx = lower.rfind("<script>")
        if idx != -1:
            patched = text[:idx] + INJECTED_BRIDGE_SCRIPT + text[idx:]
        else:
            b_idx = lower.rfind("</body>")
            if b_idx != -1:
                patched = text[:b_idx] + INJECTED_BRIDGE_SCRIPT + text[b_idx:]
            else:
                patched = text + INJECTED_BRIDGE_SCRIPT
        return patched.encode("utf-8")

    def get_patched_html(self, force_refresh: bool = False) -> bytes:
        with self.lock:
            self._last_refresh_warning = ""
            if not force_refresh and self._cached_patched_bytes is not None:
                return self._cached_patched_bytes
            cache_path = _cache_html_path()
            if force_refresh:
                try:
                    raw = _fetch_remote_studio_html()
                    self._cached_source = "remote"
                    self._cached_patched_bytes = self._patch(raw)
                    return self._cached_patched_bytes
                except Exception as exc:
                    # Graceful offline fallback: keep cached copy instead of showing an error page!
                    if os.path.isfile(cache_path):
                        self._last_refresh_warning = f"Offline fallback (cache kept): {exc}"
                        if self._cached_patched_bytes is None:
                            self._cached_source = "cache"
                            self._cached_patched_bytes = self._patch(open(cache_path, "rb").read())
                        return self._cached_patched_bytes
                    raise
            if os.path.isfile(LOCAL_ASSETS_HTML):
                raw = open(LOCAL_ASSETS_HTML, "rb").read()
                self._cached_source = "local"
                self._cached_patched_bytes = self._patch(raw)
                return self._cached_patched_bytes
            if os.path.isfile(cache_path):
                # Automatic lightweight 60-byte version.json SHA-256 check once per OrcaSlicer session!
                if not self._startup_checked:
                    self._startup_checked = True
                    local_sha = _load_cache_sha()
                    try:
                        remote_sha = _fetch_remote_sha(timeout=4.0)
                        if remote_sha and remote_sha != local_sha:
                            fresh = _fetch_remote_studio_html(timeout=30.0)
                            self._cached_source = "remote-auto"
                            self._cached_patched_bytes = self._patch(fresh)
                            return self._cached_patched_bytes
                        self._cached_source = "cache-verified"
                    except Exception:
                        self._cached_source = "cache-offline"
                raw = open(cache_path, "rb").read()
                if not self._cached_source:
                    self._cached_source = "cache"
                self._cached_patched_bytes = self._patch(raw)
                return self._cached_patched_bytes
            self._startup_checked = True
            raw = _fetch_remote_studio_html()
            self._cached_source = "remote"
            self._cached_patched_bytes = self._patch(raw)
            return self._cached_patched_bytes


# --------------------------------------------------------------------------- #
# Minimal Full-Viewport Tab Wrapper (v2.0.0 — zero UI duplication!)
# Tour, About (7 Profiles), Slicer Menu, Favicon & Set-to-Plate live natively
# inside Camper Studio and talk to OrcaSlicer via window.__ORCA_BRIDGE__.
# --------------------------------------------------------------------------- #
def _build_wrapper_html(port: int, cfg: dict) -> str:
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<link rel="icon" type="image/svg+xml" href="{FAVICON_DATA_URI}">
<style>
  html, body {{
    margin: 0; padding: 0; width: 100%; height: 100%;
    overflow: hidden; background: #14171c; color: #e5e7eb;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }}
  iframe {{ width: 100%; height: 100%; border: 0; display: block; background: #0f1217; }}
  .overlay {{
    position: fixed; inset: 0; z-index: 20;
    background: rgba(15, 18, 23, 0.96);
    display: flex; flex-direction: column; align-items: center; justify-content: center;
    gap: 14px; text-align: center; padding: 24px;
  }}
  .overlay.hidden {{ display: none; }}
  .spinner {{
    width: 36px; height: 36px; border-radius: 50%;
    border: 3px solid #2b3340; border-top-color: #ea580c;
    animation: spin 0.85s linear infinite;
  }}
  @keyframes spin {{ to {{ transform: rotate(360deg); }} }}
  button.primary {{
    background: #ea580c; border: 1px solid #f97316; color: #fff; font-weight: 700;
    border-radius: 8px; padding: 8px 16px; font-size: 13px; cursor: pointer;
  }}
  button.primary:hover {{ background: #c2410c; }}
</style>
</head>
<body>
  <iframe id="studio-frame" src="about:blank" allow="clipboard-write"></iframe>
  <div id="boot-overlay" class="overlay">
    <img src="{FAVICON_DATA_URI}" alt="Camper Studio" width="44" height="44" style="border-radius:10px;">
    <div class="spinner"></div>
    <div style="font-size:15px;font-weight:700;">Camper Door Organizer Studio • v{PLUGIN_VERSION}</div>
    <div id="boot-sub" style="font-size:12.5px;color:#94a3b8;max-width:420px;">Loading 3D Studio...</div>
    <button id="btn-boot-retry" class="primary" style="display:none;margin-top:4px;">Retry</button>
  </div>
<script>
  const isDE = (navigator.language || "").toLowerCase().startsWith("de");
  const T = isDE ? {{
    bootSub: "Warte auf Freigaben & lade 3D-Studio von n0w3-camper.pages.dev...",
    bootRetry: (n) => "Warte auf Freigaben / Netzwerk... automatischer Versuch " + n,
    bootFail: "Konnte Studio nicht laden. Bitte Internetverbindung prüfen und erneut versuchen.",
    retryBtn: "Erneut versuchen",
    updated: "✓ Studio aktualisiert (n0w3-camper.pages.dev)!",
    offlineFallback: "Offline — bestehender Cache bleibt aktiv."
  }} : {{
    bootSub: "Waiting for permissions & loading 3D Studio from n0w3-camper.pages.dev...",
    bootRetry: (n) => "Waiting for permissions / network... auto-retry " + n,
    bootFail: "Could not load Studio. Please check your internet connection and retry.",
    retryBtn: "Retry now",
    updated: "✓ Studio updated from n0w3-camper.pages.dev!",
    offlineFallback: "Offline — kept existing local cache."
  }};

  const frame = document.getElementById("studio-frame");
  const bootOverlay = document.getElementById("boot-overlay");
  const bootSub = document.getElementById("boot-sub");
  const btnBootRetry = document.getElementById("btn-boot-retry");
  bootSub.textContent = T.bootSub;
  btnBootRetry.textContent = T.retryBtn;

  let bootAttempts = 0;
  let studioLoaded = false;
  let bootTimer = null;
  let lastState = null;

  function postOrca(obj) {{
    try {{
      if (window.orca && typeof window.orca.postMessage === "function") {{
        window.orca.postMessage(obj);
      }}
    }} catch (e) {{}}
  }}

  function pushToFrame(obj) {{
    try {{
      if (frame.contentWindow) {{
        frame.contentWindow.postMessage(Object.assign({{ target: "camper-studio-bridge" }}, obj), "*");
      }}
    }} catch (e) {{}}
  }}

  function loadStudioFrame() {{
    frame.src = "http://127.0.0.1:{port}/?t=" + Date.now();
    setTimeout(() => {{
      if (!studioLoaded) {{
        studioLoaded = true;
        bootOverlay.classList.add("hidden");
        if (lastState) pushToFrame(Object.assign({{ command: "orca_state" }}, lastState));
      }}
    }}, 2500);
  }}

  function scheduleBootRetry(errText) {{
    if (studioLoaded) return;
    if (bootAttempts < 40) {{
      clearTimeout(bootTimer);
      bootTimer = setTimeout(bootStudio, 1200);
    }} else {{
      bootSub.textContent = T.bootFail + (errText ? " (" + errText + ")" : "");
      btnBootRetry.style.display = "inline-block";
    }}
  }}

  function bootStudio() {{
    if (studioLoaded) return;
    bootAttempts++;
    btnBootRetry.style.display = "none";
    if (bootAttempts > 1) bootSub.textContent = T.bootRetry(bootAttempts);
    if (window.orca && typeof window.orca.postMessage === "function") {{
      postOrca({{ command: "prepare" }});
      clearTimeout(bootTimer);
      bootTimer = setTimeout(() => {{ if (!studioLoaded) scheduleBootRetry(""); }}, 8000);
    }} else {{
      fetch("http://127.0.0.1:{port}/api/prepare?t=" + Date.now())
        .then(r => r.json())
        .then(res => {{
          if (res && res.ok) loadStudioFrame();
          else scheduleBootRetry(res && res.error ? res.error : "");
        }})
        .catch(() => scheduleBootRetry(""));
    }}
  }}
  btnBootRetry.addEventListener("click", () => {{ bootAttempts = 0; bootStudio(); }});

  window.addEventListener("message", (ev) => {{
    const d = ev.data || {{}};
    if (d.source !== "camper-studio-bridge") return;
    if (d.event === "bridge_ready") {{
      studioLoaded = true;
      bootOverlay.classList.add("hidden");
      if (lastState) pushToFrame(Object.assign({{ command: "orca_state" }}, lastState));
      else postOrca({{ command: "ready" }});
    }} else if (d.event === "orca_cmd" && d.payload) {{
      postOrca(d.payload);
    }} else if ((d.event === "saved" || d.event === "set_saved") && Array.isArray(d.history)) {{
      if (!lastState) lastState = {{}};
      lastState.history = d.history;
      pushToFrame({{ command: "orca_state", history: d.history }});
    }}
  }});

  if (window.orca && typeof window.orca.onMessage === "function") {{
    window.orca.onMessage((msg) => {{
      if (!msg) return;
      if (msg.command === "prepared") {{
        clearTimeout(bootTimer);
        if (msg.ok) loadStudioFrame();
        else scheduleBootRetry(msg.error || "");
      }} else if (msg.command === "refreshed") {{
        if (msg.ok) {{
          frame.src = "http://127.0.0.1:{port}/?t=" + Date.now();
          setTimeout(() => pushToFrame({{ command: "orca_toast", text: T.updated, kind: "ok" }}), 600);
        }} else {{
          pushToFrame({{ command: "orca_toast", text: T.offlineFallback, kind: "err" }});
        }}
      }} else if (msg.command === "state") {{
        lastState = msg;
        pushToFrame(Object.assign({{ command: "orca_state" }}, msg));
      }} else if (msg.command === "status") {{
        pushToFrame({{ command: "orca_toast", text: msg.text || "", kind: msg.kind || "ok" }});
      }}
    }});
  }}
  postOrca({{ command: "ready" }});
  bootStudio();
</script>
</body>
</html>"""

CONFIG_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><style>
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: #1e222a; color: #e5e7eb; padding: 16px; font-size: 13px; }
  label { display: block; margin: 10px 0; }
  input[type=text] { width: 100%; box-sizing: border-box; padding: 6px 8px; background: #14171c; color: #fff; border: 1px solid #39465c; border-radius: 6px; margin-top: 4px; }
  button { margin-top: 14px; background: #ea580c; color: #fff; border: 0; border-radius: 6px; padding: 7px 14px; font-weight: 600; cursor: pointer; }
</style></head><body>
  <h3>Camper Door Organizer — Settings</h3>
  <label><input type="checkbox" id="auto_load_into_plate"> Automatically load exported STLs onto the active OrcaSlicer build plate</label>
  <label><input type="checkbox" id="single_instance_handoff"> Deliver into running OrcaSlicer window (no second window)</label>
  <label>Output folder (blank = persistent plugin storage):<input type="text" id="output_dir" placeholder="Default: OrcaSlicer plugin_data generated/"></label>
  <button id="save">Save</button>
<script>
  function post(o){ if(window.orca && orca.postMessage) orca.postMessage(o); }
  if(window.orca && orca.onMessage){
    orca.onMessage(m => {
      if(m && m.command === "settings" && m.settings){
        document.getElementById("auto_load_into_plate").checked = !!m.settings.auto_load_into_plate;
        document.getElementById("single_instance_handoff").checked = !!m.settings.single_instance_handoff;
        document.getElementById("output_dir").value = m.settings.output_dir || "";
      }
    });
  }
  document.getElementById("save").addEventListener("click", () => {
    post({
      command: "save_settings",
      settings: {
        auto_load_into_plate: document.getElementById("auto_load_into_plate").checked,
        single_instance_handoff: document.getElementById("single_instance_handoff").checked,
        output_dir: document.getElementById("output_dir").value.trim()
      }
    });
  });
  post({ command: "get_settings" });
</script>
</body></html>"""


# --------------------------------------------------------------------------- #
# OrcaSlicer Pages Capability + Plugin Registration
# --------------------------------------------------------------------------- #
class CamperDoorOrganizerPage(orca.pages.PagesPluginCapabilityBase):
    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()
        self._cfg = dict(DEFAULT_CONFIG)
        self._server = _LocalStudioServer(self)
        self._history = None

    def get_name(self):
        return "Camper Studio"

    def get_icon(self):
        try:
            icon_path = os.path.join(_storage_root(), "camper_studio_icon.svg")
            raw = FAVICON_SVG.encode("utf-8")
            if not os.path.isfile(icon_path) or open(icon_path, "rb").read() != raw:
                part = icon_path + ".part"
                with open(part, "wb") as f:
                    f.write(raw)
                os.replace(part, icon_path)
            return icon_path
        except Exception:
            return "topbar_store"

    def get_default_config(self):
        return dict(DEFAULT_CONFIG)

    def has_config_ui(self):
        return True

    def get_config_ui(self):
        return CONFIG_PAGE

    def _get_history(self) -> list[dict]:
        if self._history is None:
            self._history = _load_history()
        return self._history

    def record_history(self, path: str, filename: str, size_kb: float) -> list[dict]:
        with self._lock:
            hist = [it for it in self._get_history() if it.get("path") != path]
            hist.insert(0, {"path": path, "filename": filename, "size_kb": size_kb, "ts": int(time.time())})
            self._history = hist[:HISTORY_MAX]
            _save_history(self._history)
            return list(self._history)

    def current_config(self) -> dict:
        with self._lock:
            merged = dict(DEFAULT_CONFIG)
            try:
                if hasattr(self, "get_config"):
                    host_cfg = self.get_config()
                    if isinstance(host_cfg, dict):
                        merged.update(host_cfg)
            except Exception:
                pass
            merged.update(self._cfg)
            return merged

    def get_ui(self):
        port = self._server.ensure_started()
        return _build_wrapper_html(port, self.current_config())

    def _post(self, payload: dict) -> None:
        try:
            self.post_message(payload)
        except Exception:
            pass

    def on_message(self, msg):
        msg = msg if isinstance(msg, dict) else {}
        cmd = msg.get("command")
        try:
            if cmd == "ready":
                cfg = self.current_config()
                with self._lock:
                    hist = list(self._get_history())
                self._post({
                    "command": "state",
                    "auto_load": bool(cfg.get("auto_load_into_plate", True)),
                    "tour_seen": bool(cfg.get("tour_seen", False)),
                    "history": hist,
                    "apps": desktop_apps_public(),
                })
            elif cmd == "set_tour_seen":
                with self._lock:
                    self._cfg["tour_seen"] = True
                self._persist_cfg()
            elif cmd == "prepare":
                def _do_prepare():
                    try:
                        self._server.get_patched_html(force_refresh=False)
                        self._post({"command": "prepared", "ok": True, "meta": self._server.meta_info()})
                    except Exception as exc:
                        self._post({"command": "prepared", "ok": False, "error": str(exc)})
                threading.Thread(target=_do_prepare, name="CamperPrepare", daemon=True).start()
            elif cmd == "refresh":
                def _do_refresh():
                    try:
                        self._server.get_patched_html(force_refresh=True)
                        self._post({"command": "refreshed", "ok": True, "meta": self._server.meta_info()})
                    except Exception as exc:
                        self._post({"command": "refreshed", "ok": False, "error": str(exc), "meta": self._server.meta_info()})
                threading.Thread(target=_do_refresh, name="CamperRefresh", daemon=True).start()
            elif cmd == "set_auto_load":
                val = bool(msg.get("enabled", True))
                with self._lock:
                    self._cfg["auto_load_into_plate"] = val
                self._persist_cfg()
                self._post({"command": "status", "text": f"Auto-Load {'ON' if val else 'OFF'}.", "kind": "ok"})
            elif cmd == "load_path":
                target = str(msg.get("path") or "")
                target_app = str(msg.get("app") or "orca").strip().lower()
                cfg = self.current_config()
                root = _output_root(cfg)
                if not target or not os.path.isfile(target):
                    self._post({"command": "status", "text": "File no longer exists on disk.", "kind": "err"})
                    return
                app_name, _ = open_in_desktop_app(
                    target_app,
                    target,
                    root,
                    single_instance=bool(cfg.get("single_instance_handoff", True)),
                )
                self._post({"command": "status", "text": f"✓ Loaded {os.path.basename(target)} -> {app_name}!", "kind": "ok"})
            elif cmd == "open_folder":
                reveal_folder(_output_root(self.current_config()))
                self._post({"command": "status", "text": "Opened output folder.", "kind": "ok"})
            elif cmd == "open_external":
                url = str(msg.get("url") or "").strip()
                if url not in ALLOWED_EXTERNAL_URLS:
                    self._post({"command": "status", "text": "Blocked external URL.", "kind": "err"})
                    return
                webbrowser.open(url, new=2)
                self._post({"command": "status", "text": f"Opened {url}", "kind": "ok"})
            elif cmd == "get_settings":
                self._post({"command": "settings", "settings": self.current_config()})
            elif cmd == "save_settings":
                new_cfg = msg.get("settings") or {}
                with self._lock:
                    for k in DEFAULT_CONFIG:
                        if k in new_cfg:
                            self._cfg[k] = new_cfg[k]
                self._persist_cfg()
                self._post({"command": "settings", "settings": self.current_config()})
                self._post({"command": "status", "text": "Settings saved.", "kind": "ok"})
        except Exception as exc:
            self._post({"command": "status", "text": f"Error: {exc}", "kind": "err"})

    def _persist_cfg(self) -> None:
        try:
            if hasattr(self, "set_config"):
                self.set_config(self.current_config())
        except Exception:
            pass


@orca.plugin
class CamperDoorOrganizerPlugin(orca.base):
    def register_capabilities(self):
        orca.register_capability(CamperDoorOrganizerPage)
