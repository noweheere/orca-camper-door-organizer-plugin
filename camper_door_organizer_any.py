# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "Camper Door Organizer Generator"
# description = "Parametric 3D Camper Door Organizer (33 Modules, 12-deg Driver/Passenger Hooks, Fit Gauges & Custom Generator) inside OrcaSlicer — sends generated STLs straight onto the active build plate."
# author = "noweheere"
# version = "1.1.0"
# ///
"""Camper Door Organizer Generator — Single-file OrcaSlicer Hub Pages plugin by n0w3 / noweheere.

v1.1.0 Highlights:
- Uses `orca.host.plugin.storage()` (with safe fallback) so offline cache & generated STLs survive
  Orca Cloud Hub plugin updates.
- Built-in History picker in the top bar to re-load any previously generated STL onto the plate.
- Graceful offline fallback on manual Update (never replaces the working studio with an error page).
- In-studio floating toast + 800 ms duplicate-click debounce.
- Automatic DE/EN UI language detection for international Orca Hub users.
- Strict HTTPS host allowlist (`n0w3-camper.pages.dev` only, verified across redirects).
"""

from __future__ import annotations

import ctypes
import datetime
import html
import http.server
import json
import os
import re
import socketserver
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import orca


PLUGIN_TAG = "Camper Door Organizer Generator"
PLUGIN_VERSION = "1.1.0"
PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
LOCAL_ASSETS_HTML = os.path.join(PLUGIN_DIR, "assets", "Camper-Studio.html")

ALLOWED_HOSTS = frozenset({"n0w3-camper.pages.dev"})
STUDIO_REMOTE_URL = "https://n0w3-camper.pages.dev/"
MAX_HTML_BYTES = 25 * 1024 * 1024    # 25 MiB cap for studio bundle
MAX_UPLOAD_BYTES = 120 * 1024 * 1024 # 120 MiB cap for generated STL/3MF
HISTORY_MAX = 30
WM_COPYDATA = 0x004A

DEFAULT_CONFIG = {
    "auto_load_into_plate": True,
    "single_instance_handoff": True,
    "output_dir": "",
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


def _load_into_running_window(path: str) -> bool:
    if not sys.platform.startswith("win"):
        return False
    hwnd = _win_main_window()
    if not hwnd:
        return False
    payload = _escape_strings_cstyle([_host_executable() or "orca-slicer", path])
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


def open_in_orca(path: str, root: str, single_instance: bool = True) -> str:
    path = os.path.abspath(path)
    if not _inside(root, path) or not os.path.isfile(path):
        raise RuntimeError("Refused to open a file outside the plugin output folder.")
    if single_instance:
        try:
            if _load_into_running_window(path):
                return "window"
        except Exception:
            pass
    exe = _host_executable()
    if not exe or not os.path.isfile(exe) or "python" in os.path.basename(exe).lower():
        raise RuntimeError("Could not resolve OrcaSlicer executable.")
    flag = "--single-instance" if single_instance else "--no-single-instance"
    env, cwd = _child_environment()
    subprocess.Popen([exe, flag, path], shell=False, close_fds=True, env=env, cwd=cwd)
    return exe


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
        "position:fixed;right:16px;bottom:16px;z-index:2147483647;max-width:380px;" +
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
    el._timer = setTimeout(() => { el.style.opacity = "0"; }, 4200);
  }

  function notifyParent(payload) {
    try {
      window.parent.postMessage(Object.assign({ source: "camper-studio-bridge" }, payload), "*");
    } catch (e) {}
  }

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
        const endpoint = isModel
          ? "/api/load_model?name=" + encodeURIComponent(filename)
          : "/api/save_file?name=" + encodeURIComponent(filename);

        notifyParent({
          event: "progress",
          filename,
          text: isModel ? ("Sending " + filename + " to OrcaSlicer...") : ("Saving " + filename + "...")
        });

        fetch(endpoint, {
          method: "POST",
          headers: { "Content-Type": "application/octet-stream" },
          body: blob
        })
          .then(r => r.json())
          .then(res => {
            if (res && res.ok) {
              const msg = isModel
                ? (res.loaded ? ("✓ " + res.filename + " -> OrcaSlicer Build Plate!") : ("✓ Saved " + res.filename))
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

    def ensure_started(self) -> int:
        with self.lock:
            if self.server is not None and self.port:
                return self.port
            owner = self

            class Handler(http.server.BaseHTTPRequestHandler):
                def log_message(self, fmt, *args):
                    pass

                def _send_json(self, status: int, obj: dict):
                    raw = json.dumps(obj).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self):
                    parsed = urllib.parse.urlparse(self.path)
                    qs = urllib.parse.parse_qs(parsed.query)
                    if parsed.path == "/api/meta":
                        self._send_json(200, owner.meta_info())
                        return
                    force_refresh = (qs.get("refresh") or ["0"])[0] == "1"
                    if parsed.path in ("/", "/index.html", "/Camper-Studio.html"):
                        try:
                            body = owner.get_patched_html(force_refresh=force_refresh)
                        except Exception as exc:
                            err_html = (
                                "<html><body style='background:#14171c;color:#e5e7eb;font-family:sans-serif;padding:28px'>"
                                "<h2>Camper Door Organizer could not be loaded</h2>"
                                "<p>First launch requires an internet connection to fetch and cache "
                                "<code>https://n0w3-camper.pages.dev/</code>.</p>"
                                f"<pre style='color:#f87171'>{html.escape(str(exc))}</pre>"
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
                        if parsed.path == "/api/load_model" and cfg.get("auto_load_into_plate", True):
                            open_in_orca(dest, root, single_instance=bool(cfg.get("single_instance_handoff", True)))
                            loaded = True

                        hist = owner.page_ref.record_history(dest, fname, round(len(payload) / 1024.0, 1))
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "filename": fname,
                                "path": dest,
                                "loaded": loaded,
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
        idx = lower.rfind("</body>")
        if idx != -1:
            patched = text[:idx] + INJECTED_BRIDGE_SCRIPT + text[idx:]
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
                raw = open(cache_path, "rb").read()
                self._cached_source = "cache"
                self._cached_patched_bytes = self._patch(raw)
                return self._cached_patched_bytes
            raw = _fetch_remote_studio_html()
            self._cached_source = "remote"
            self._cached_patched_bytes = self._patch(raw)
            return self._cached_patched_bytes


# --------------------------------------------------------------------------- #
# Compact Outer Tab UI (~6 KB, bilingual DE/EN, History selector, Update btn)
# --------------------------------------------------------------------------- #
def _build_wrapper_html(port: int, cfg: dict) -> str:
    auto_on = "true" if cfg.get("auto_load_into_plate", True) else "false"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<style>
  html, body {{
    margin: 0; padding: 0; width: 100%; height: 100%;
    overflow: hidden; background: #14171c; color: #e5e7eb;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    display: flex; flex-direction: column;
  }}
  .orca-bar {{
    height: 42px; min-height: 42px;
    background: #1b2028; border-bottom: 1px solid #2b3340;
    display: flex; align-items: center; justify-content: space-between;
    padding: 0 12px; gap: 10px; font-size: 12.5px;
  }}
  .orca-left {{ display: flex; align-items: center; gap: 10px; min-width: 0; }}
  .badge {{
    background: #ea580c; color: #fff; font-weight: 700;
    padding: 2px 8px; border-radius: 999px; font-size: 11px; letter-spacing: 0.3px; flex-shrink: 0;
  }}
  .status {{
    color: #94a3b8; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }}
  .status.ok {{ color: #4ade80; }}
  .status.warn {{ color: #fbbf24; }}
  .status.err {{ color: #f87171; }}
  .orca-actions {{ display: flex; align-items: center; gap: 6px; flex-shrink: 0; }}
  select, button {{
    background: #27303f; color: #e5e7eb; border: 1px solid #39465c;
    border-radius: 6px; padding: 4px 9px; font-size: 12px; cursor: pointer;
  }}
  select {{ max-width: 210px; }}
  button:hover, select:hover {{ background: #334155; }}
  button.active {{ background: #0f766e; border-color: #14b8a6; color: #fff; }}
  button:disabled, select:disabled {{ opacity: 0.45; cursor: default; }}
  iframe {{ flex: 1; width: 100%; border: 0; background: #0f1217; }}
</style>
</head>
<body>
  <div class="orca-bar">
    <div class="orca-left">
      <span class="badge">n0w3 • v{PLUGIN_VERSION}</span>
      <span id="status" class="status">Ready — every STL export loads straight onto your OrcaSlicer build plate!</span>
    </div>
    <div class="orca-actions">
      <select id="sel-history" disabled title="Previously generated STLs"><option value="">History (0)</option></select>
      <button id="btn-load-sel" disabled>Load</button>
      <button id="btn-auto" class="{'active' if auto_on == 'true' else ''}">Auto-Load: {'ON' if auto_on == 'true' else 'OFF'}</button>
      <button id="btn-refresh" title="Fetch latest update from n0w3-camper.pages.dev">Update</button>
      <button id="btn-folder" title="Open generated STL folder">Folder</button>
    </div>
  </div>
  <iframe id="studio-frame" src="http://127.0.0.1:{port}/" allow="clipboard-write"></iframe>
<script>
  const isDE = (navigator.language || "").toLowerCase().startsWith("de");
  const T = isDE ? {{
    ready: "Bereit — jeder STL-Export landet direkt auf deinem OrcaSlicer-Druckbett!",
    histEmpty: "Verlauf (0)",
    histLabel: "Verlauf",
    load: "Laden",
    autoOn: "Auto-Load: AN",
    autoOff: "Auto-Load: AUS",
    update: "Update",
    folder: "Ordner",
    updating: "Suche Update von n0w3-camper.pages.dev...",
    updated: "✓ Generator aktualisiert (n0w3-camper.pages.dev)!",
    offlineFallback: "Offline — bestehender Cache bleibt aktiv.",
    loaded: (n, kb) => "✓ " + n + " (" + kb + " KB) direkt aufs Druckbett geladen!",
    saved: (n) => "✓ " + n + " gespeichert (Auto-Load AUS)",
    savedFile: (n) => "✓ Datei gespeichert: " + n
  }} : {{
    ready: "Ready — every STL export loads straight onto your OrcaSlicer build plate!",
    histEmpty: "History (0)",
    histLabel: "History",
    load: "Load",
    autoOn: "Auto-Load: ON",
    autoOff: "Auto-Load: OFF",
    update: "Update",
    folder: "Folder",
    updating: "Checking n0w3-camper.pages.dev for updates...",
    updated: "✓ Generator updated from n0w3-camper.pages.dev!",
    offlineFallback: "Offline — kept existing local cache.",
    loaded: (n, kb) => "✓ Loaded " + n + " (" + kb + " KB) onto build plate!",
    saved: (n) => "✓ Saved " + n + " (Auto-Load OFF)",
    savedFile: (n) => "✓ Saved file: " + n
  }};

  let autoLoad = {auto_on};
  const statusEl = document.getElementById("status");
  const selHistory = document.getElementById("sel-history");
  const btnLoadSel = document.getElementById("btn-load-sel");
  const btnAuto = document.getElementById("btn-auto");
  const btnRefresh = document.getElementById("btn-refresh");
  const btnFolder = document.getElementById("btn-folder");
  const frame = document.getElementById("studio-frame");

  btnLoadSel.textContent = T.load;
  btnRefresh.textContent = T.update;
  btnFolder.textContent = T.folder;
  statusEl.textContent = T.ready;
  btnAuto.textContent = autoLoad ? T.autoOn : T.autoOff;

  function setStatus(text, cls) {{
    statusEl.textContent = text;
    statusEl.className = "status" + (cls ? " " + cls : "");
  }}

  function renderHistory(items) {{
    selHistory.innerHTML = "";
    if (!items || !items.length) {{
      const o = document.createElement("option");
      o.value = "";
      o.textContent = T.histEmpty;
      selHistory.appendChild(o);
      selHistory.disabled = true;
      btnLoadSel.disabled = true;
      return;
    }}
    items.forEach((it, idx) => {{
      const o = document.createElement("option");
      o.value = it.path;
      o.textContent = (idx === 0 ? "★ " : "") + it.filename + " (" + it.size_kb + " KB)";
      selHistory.appendChild(o);
    }});
    selHistory.disabled = false;
    btnLoadSel.disabled = false;
  }}

  function postOrca(obj) {{
    try {{
      if (window.orca && typeof window.orca.postMessage === "function") {{
        window.orca.postMessage(obj);
      }}
    }} catch (e) {{}}
  }}

  btnAuto.addEventListener("click", () => {{
    autoLoad = !autoLoad;
    btnAuto.className = autoLoad ? "active" : "";
    btnAuto.textContent = autoLoad ? T.autoOn : T.autoOff;
    postOrca({{ command: "set_auto_load", enabled: autoLoad }});
  }});

  btnLoadSel.addEventListener("click", () => {{
    const p = selHistory.value;
    if (!p) return;
    postOrca({{ command: "load_path", path: p }});
  }});

  btnRefresh.addEventListener("click", () => {{
    setStatus(T.updating, "");
    fetch("http://127.0.0.1:{port}/api/refresh", {{ method: "POST" }})
      .then(r => r.json())
      .then(res => {{
        if (res && res.ok) {{
          frame.src = "http://127.0.0.1:{port}/?t=" + Date.now();
          setStatus(T.updated, "ok");
        }} else {{
          setStatus(T.offlineFallback, "warn");
        }}
      }})
      .catch(() => setStatus(T.offlineFallback, "warn"));
  }});

  btnFolder.addEventListener("click", () => postOrca({{ command: "open_folder" }}));

  window.addEventListener("message", (ev) => {{
    const d = ev.data || {{}};
    if (d.source !== "camper-studio-bridge") return;
    if (d.event === "bridge_ready") {{
      setStatus(T.ready, "");
    }} else if (d.event === "progress") {{
      setStatus(d.text || "Exporting...", "");
    }} else if (d.event === "saved") {{
      if (Array.isArray(d.history)) renderHistory(d.history);
      if (d.is_model) {{
        setStatus(d.loaded ? T.loaded(d.filename, d.size_kb) : T.saved(d.filename), "ok");
      }} else {{
        setStatus(T.savedFile(d.filename), "ok");
      }}
    }} else if (d.event === "error") {{
      setStatus("Error: " + (d.error || "Unknown"), "err");
    }}
  }});

  if (window.orca && typeof window.orca.onMessage === "function") {{
    window.orca.onMessage((msg) => {{
      if (!msg) return;
      if (msg.command === "status") {{
        setStatus(msg.text || "", msg.kind || "");
      }} else if (msg.command === "state") {{
        if (typeof msg.auto_load === "boolean") {{
          autoLoad = msg.auto_load;
          btnAuto.className = autoLoad ? "active" : "";
          btnAuto.textContent = autoLoad ? T.autoOn : T.autoOff;
        }}
        if (Array.isArray(msg.history)) renderHistory(msg.history);
      }}
    }});
  }}
  postOrca({{ command: "ready" }});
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
        return "Camper Organizer"

    def get_icon(self):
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
                    "history": hist,
                })
            elif cmd == "set_auto_load":
                val = bool(msg.get("enabled", True))
                with self._lock:
                    self._cfg["auto_load_into_plate"] = val
                self._persist_cfg()
                self._post({"command": "status", "text": f"Auto-Load {'ON' if val else 'OFF'}.", "kind": "ok"})
            elif cmd == "load_path":
                target = str(msg.get("path") or "")
                cfg = self.current_config()
                root = _output_root(cfg)
                if not target or not os.path.isfile(target):
                    self._post({"command": "status", "text": "File no longer exists on disk.", "kind": "err"})
                    return
                open_in_orca(target, root, single_instance=bool(cfg.get("single_instance_handoff", True)))
                self._post({"command": "status", "text": f"✓ Loaded {os.path.basename(target)} onto build plate!", "kind": "ok"})
            elif cmd == "open_folder":
                reveal_folder(_output_root(self.current_config()))
                self._post({"command": "status", "text": "Opened output folder.", "kind": "ok"})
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
